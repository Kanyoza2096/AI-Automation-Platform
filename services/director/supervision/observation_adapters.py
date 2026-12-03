"""Bounded, read-only evidence adapters for Persistent Director supervision.

These adapters normalize existing canonical sources. They never refresh
providers, write events, mutate missions, enqueue triggers, admit work, or
grant execution authority. Source-specific provenance is preserved rather
than inferred from source labels.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable

from .contracts import (
    ObservationReceipt,
    ReceiptDisposition,
    ScopeType,
    SupervisorScope,
)


class ObservationBatchStatus(str, Enum):
    AVAILABLE = "available"
    EMPTY = "empty"
    UNKNOWN = "unknown"
    UNAVAILABLE = "unavailable"
    FAILED = "failed"
    STALE = "stale"


class ObservationCompleteness(str, Enum):
    COMPLETE = "complete"
    PARTIAL = "partial"
    UNKNOWN = "unknown"


class ObservationProvenance(str, Enum):
    VERIFIED = "verified"
    NOT_APPLICABLE_BY_CONTRACT = "not_applicable_by_contract"
    UNVERIFIED = "unverified"
    INVALID = "invalid"


@dataclass(frozen=True)
class NormalizedObservation:
    """A bounded source fact. It is not, by itself, a trigger or an approval."""

    observation_id: str
    scope: SupervisorScope
    source_scope: SupervisorScope
    source_type: str
    source_id: str
    source_version: str
    observed_at: datetime | None
    read_at: datetime
    status: str
    source_status: str
    producer_id: str
    contract_name: str
    provenance: ObservationProvenance
    evidence_refs: tuple[str, ...] = ()
    correlation_id: str | None = None
    actor_id: str | None = None
    attributes: tuple[tuple[str, str | int | bool | None], ...] = ()
    reason_code: str | None = None

    def __post_init__(self) -> None:
        for name in (
            "observation_id", "source_type", "source_id", "source_version",
            "status", "source_status", "producer_id", "contract_name",
        ):
            value = str(getattr(self, name) or "").strip()
            if not value or len(value) > 256 or "\n" in value or "\r" in value:
                raise ValueError(f"normalized_observation_{name}_invalid")
            object.__setattr__(self, name, value)
        if not isinstance(self.scope, SupervisorScope) or not isinstance(self.source_scope, SupervisorScope):
            raise ValueError("normalized_observation_scope_invalid")
        if not isinstance(self.provenance, ObservationProvenance):
            raise ValueError("normalized_observation_provenance_invalid")
        if self.status not in {item.value for item in ObservationBatchStatus}:
            raise ValueError("normalized_observation_status_invalid")
        if self.observed_at is not None and self.observed_at.tzinfo is None:
            raise ValueError("normalized_observation_time_must_be_aware")
        if self.read_at.tzinfo is None:
            raise ValueError("normalized_observation_read_time_must_be_aware")
        refs = tuple(str(item).strip() for item in self.evidence_refs)
        if len(refs) > 10 or any(not item or len(item) > 512 for item in refs):
            raise ValueError("normalized_observation_evidence_refs_invalid")
        if len(refs) != len(set(refs)):
            raise ValueError("normalized_observation_duplicate_evidence_ref")
        object.__setattr__(self, "evidence_refs", refs)
        if self.correlation_id is not None:
            correlation = str(self.correlation_id).strip()
            if not correlation or len(correlation) > 160:
                raise ValueError("normalized_observation_correlation_id_invalid")
            object.__setattr__(self, "correlation_id", correlation)
        if self.actor_id is not None:
            actor = str(self.actor_id).strip()
            if not actor or len(actor) > 160:
                raise ValueError("normalized_observation_actor_id_invalid")
            object.__setattr__(self, "actor_id", actor)
        attrs = tuple(self.attributes)
        if len(attrs) > 32:
            raise ValueError("normalized_observation_attributes_too_large")
        for key, value in attrs:
            if not isinstance(key, str) or not key.strip() or len(key) > 80:
                raise ValueError("normalized_observation_attribute_key_invalid")
            if not isinstance(value, (str, int, bool, type(None))):
                raise ValueError("normalized_observation_attribute_value_invalid")
            if isinstance(value, str) and len(value) > 512:
                raise ValueError("normalized_observation_attribute_value_too_long")
        object.__setattr__(self, "attributes", attrs)
        if self.reason_code is not None:
            reason = str(self.reason_code).strip()
            if not reason or len(reason) > 120:
                raise ValueError("normalized_observation_reason_invalid")
            object.__setattr__(self, "reason_code", reason)

    def to_receipt(self, *, cycle_id: str) -> ObservationReceipt | None:
        """Project one timestamped fact into the existing durable receipt contract."""
        if self.observed_at is None:
            return None
        if self.provenance is ObservationProvenance.INVALID:
            disposition = ReceiptDisposition.QUARANTINED
        elif self.provenance is ObservationProvenance.UNVERIFIED:
            disposition = ReceiptDisposition.REJECTED
        else:
            disposition = ReceiptDisposition.ACCEPTED
        return ObservationReceipt(
            observation_id=self.observation_id,
            cycle_id=cycle_id,
            scope=self.scope,
            source_scope=self.source_scope,
            producer_id=self.producer_id,
            contract_name=self.contract_name,
            source_version=self.source_version,
            observed_at=self.observed_at,
            disposition=disposition,
            evidence_ref=self.evidence_refs[0] if self.evidence_refs else self.source_id,
            correlation_id=self.correlation_id,
            reason_code=self.reason_code,
        )


@dataclass(frozen=True)
class ObservationBatch:
    """One bounded result from one canonical source adapter."""

    status: ObservationBatchStatus
    observations: tuple[NormalizedObservation, ...]
    source_version: str
    read_at: datetime
    completeness: ObservationCompleteness
    next_cursor: str | None = None
    diagnostics: tuple[str, ...] = ()
    quarantined_count: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.status, ObservationBatchStatus):
            raise ValueError("observation_batch_status_invalid")
        if not isinstance(self.completeness, ObservationCompleteness):
            raise ValueError("observation_batch_completeness_invalid")
        if self.read_at.tzinfo is None:
            raise ValueError("observation_batch_read_time_must_be_aware")
        if len(self.observations) > 500:
            raise ValueError("observation_batch_limit_exceeded")
        if isinstance(self.quarantined_count, bool) or not isinstance(self.quarantined_count, int) or self.quarantined_count < 0:
            raise ValueError("observation_batch_quarantined_count_invalid")
        if self.next_cursor is not None and len(self.next_cursor) > 160:
            raise ValueError("observation_batch_cursor_too_long")
        diagnostics = tuple(str(item)[:120] for item in self.diagnostics[:20])
        object.__setattr__(self, "diagnostics", diagnostics)

    def to_receipts(self, *, cycle_id: str) -> tuple[ObservationReceipt, ...]:
        """Convert only timestamped normalized facts; missing time is never fabricated."""
        receipts = []
        for item in self.observations:
            receipt = item.to_receipt(cycle_id=cycle_id)
            if receipt is not None:
                receipts.append(receipt)
        return tuple(receipts)


def _aware_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None and value.utcoffset() is not None else None
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None and parsed.utcoffset() is not None else None


def _stable_id(*parts: str) -> str:
    material = "\n".join(str(part) for part in parts).encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def _evidence_ref(value: Any) -> str | None:
    if isinstance(value, str):
        candidate = value.strip()
        return candidate[:512] if candidate and not candidate.lower().startswith(("http://", "https://")) else None
    if isinstance(value, Mapping):
        for key in ("id", "ref", "evidence_id", "reference"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                normalized = candidate.strip()
                if not normalized.lower().startswith(("http://", "https://")):
                    return normalized[:512]
    return None


def _safe_attributes(values: Mapping[str, Any], allow: Sequence[str]) -> tuple[tuple[str, str | int | bool | None], ...]:
    result = []
    for key in allow:
        value = values.get(key)
        if isinstance(value, (str, int, bool)) or value is None:
            result.append((key, value[:512] if isinstance(value, str) else value))
    return tuple(result)


def _readiness_outcome(value: Any) -> str:
    """Map platform readiness to read outcome without erasing source vocabulary."""
    normalized = str(getattr(value, "value", value) or "").strip().lower()
    return {
        "healthy": ObservationBatchStatus.AVAILABLE.value,
        "degraded": ObservationBatchStatus.AVAILABLE.value,
        "unavailable": ObservationBatchStatus.UNAVAILABLE.value,
        "stale": ObservationBatchStatus.STALE.value,
        "unknown": ObservationBatchStatus.UNKNOWN.value,
    }.get(normalized, ObservationBatchStatus.UNKNOWN.value)


def _failed_batch(
    status: ObservationBatchStatus,
    *,
    read_at: datetime,
    diagnostic: str,
    quarantined_count: int = 0,
) -> ObservationBatch:
    return ObservationBatch(
        status=status,
        observations=(),
        source_version="unavailable",
        read_at=read_at,
        completeness=ObservationCompleteness.UNKNOWN,
        diagnostics=(diagnostic,),
        quarantined_count=quarantined_count,
    )


class PlatformStateObservationAdapter:
    """Read canonical platform/platform state through the existing read-only reader."""

    SUPPORTED_SCHEMA_VERSIONS = frozenset({2})

    def __init__(self, platform_state_reader: Any) -> None:
        if not callable(getattr(platform_state_reader, "get_snapshot", None)):
            raise ValueError("canonical_platform_state_reader_required")
        self._reader = platform_state_reader

    async def read(
        self,
        scope: SupervisorScope,
        *,
        limit: int = 100,
        now: datetime | None = None,
    ) -> ObservationBatch:
        if not isinstance(scope, SupervisorScope) or scope.scope_type is not ScopeType.PLATFORM:
            raise ValueError("platform_state_adapter_requires_platform_scope")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("platform_state_observation_limit_out_of_range")
        read_at = now or datetime.now(timezone.utc)
        if read_at.tzinfo is None:
            raise ValueError("platform_state_read_time_must_be_aware")
        try:
            snapshot = await self._reader.get_snapshot()
        except Exception:
            return _failed_batch(
                ObservationBatchStatus.UNAVAILABLE,
                read_at=read_at,
                diagnostic="platform_state_read_failed",
            )
        if snapshot is None:
            return _failed_batch(
                ObservationBatchStatus.UNKNOWN,
                read_at=read_at,
                diagnostic="platform_state_snapshot_missing",
            )
        if (
            getattr(snapshot, "scope_type", None) != "platform"
            or getattr(snapshot, "scope_id", None) != "platform"
            or getattr(snapshot, "schema_version", None) not in self.SUPPORTED_SCHEMA_VERSIONS
            or isinstance(getattr(snapshot, "revision", None), bool)
            or not isinstance(getattr(snapshot, "revision", None), int)
            or snapshot.revision < 1
        ):
            return _failed_batch(
                ObservationBatchStatus.FAILED,
                read_at=read_at,
                diagnostic="platform_state_snapshot_contract_invalid",
                quarantined_count=1,
            )

        revision = snapshot.revision
        source_version = f"revision:{revision}:schema:{snapshot.schema_version}"
        candidates: list[NormalizedObservation] = []
        scope_key = SupervisorScope(ScopeType.PLATFORM, "platform")

        for item in snapshot.services:
            readiness = str(getattr(item.readiness, "value", item.readiness))
            observed_at = getattr(item, "observed_at", None)
            refs = tuple(
                ref
                for ref in (_evidence_ref(getattr(e, "reference", None)) or _evidence_ref(getattr(e, "source", None))
                            for e in getattr(item, "evidence", ()))
                if ref
            )[:10]
            candidates.append(NormalizedObservation(
                observation_id="ps:" + _stable_id("service", str(item.service_id), str(revision))[:48],
                scope=scope_key,
                source_scope=scope_key,
                source_type="platform_state_snapshot",
                source_id=str(item.service_id),
                source_version=f"{source_version}:service:{item.service_id}:{getattr(item, 'source_version', 'unknown')}",
                observed_at=observed_at if isinstance(observed_at, datetime) and observed_at.tzinfo else None,
                read_at=read_at,
                status=_readiness_outcome(item.readiness),
                source_status=readiness,
                producer_id="platform-state-store",
                contract_name="platform_state_snapshot/v2",
                provenance=ObservationProvenance.NOT_APPLICABLE_BY_CONTRACT,
                evidence_refs=refs,
                correlation_id=next((getattr(e, "correlation_id", None) for e in getattr(item, "evidence", ()) if getattr(e, "correlation_id", None)), None),
                attributes=_safe_attributes({
                    "entity_type": "service",
                    "owner": getattr(item, "owner", None),
                    "reason": getattr(item, "reason", None),
                    "critical": getattr(item, "critical", False),
                }, ("entity_type", "owner", "reason", "critical")),
                reason_code="service_observation_time_missing" if observed_at is None else None,
            ))

        for item in snapshot.capabilities:
            readiness = str(getattr(item.readiness, "value", item.readiness))
            observed_at = getattr(item, "observed_at", None)
            candidates.append(NormalizedObservation(
                observation_id="ps:" + _stable_id("capability", str(item.capability_id), str(revision))[:48],
                scope=scope_key,
                source_scope=scope_key,
                source_type="platform_state_snapshot",
                source_id=str(item.capability_id),
                source_version=f"{source_version}:capability:{item.capability_id}",
                observed_at=observed_at if isinstance(observed_at, datetime) and observed_at.tzinfo else None,
                read_at=read_at,
                status=_readiness_outcome(item.readiness),
                source_status=readiness,
                producer_id="platform-state-store",
                contract_name="platform_state_snapshot/v2",
                provenance=ObservationProvenance.NOT_APPLICABLE_BY_CONTRACT,
                attributes=_safe_attributes({
                    "entity_type": "capability",
                    "owner_service": getattr(item, "owner_service", None),
                    "reason": getattr(item, "reason", None),
                }, ("entity_type", "owner_service", "reason")),
                reason_code="capability_observation_time_missing" if observed_at is None else None,
            ))

        for item in snapshot.observer_observations:
            readiness = str(getattr(item.readiness, "value", item.readiness))
            observed_at = getattr(item, "observed_at", None)
            refs = tuple(
                ref for ref in (
                    _evidence_ref(getattr(e, "reference", None)) or _evidence_ref(getattr(e, "source", None))
                    for e in getattr(item, "evidence", ())
                ) if ref
            )[:10]
            candidates.append(NormalizedObservation(
                observation_id="ps:" + _stable_id(
                    "observer", str(item.service_id), str(item.observer_id), str(revision)
                )[:48],
                scope=scope_key,
                source_scope=scope_key,
                source_type="platform_state_snapshot",
                source_id=f"{item.service_id}:{item.observer_id}",
                source_version=f"{source_version}:observer:{item.service_id}:{item.observer_id}:{getattr(item, 'source_version', 'unknown')}",
                observed_at=observed_at if isinstance(observed_at, datetime) and observed_at.tzinfo else None,
                read_at=read_at,
                status=_readiness_outcome(item.readiness),
                source_status=readiness,
                producer_id="platform-state-store",
                contract_name="platform_state_snapshot/v2",
                provenance=ObservationProvenance.NOT_APPLICABLE_BY_CONTRACT,
                evidence_refs=refs,
                correlation_id=getattr(item, "correlation_id", None),
                attributes=_safe_attributes({
                    "entity_type": "observer",
                    "observer_id": getattr(item, "observer_id", None),
                }, ("entity_type", "observer_id")),
                reason_code="observer_observation_time_missing" if observed_at is None else None,
            ))

        total = len(candidates)
        observations = tuple(candidates[:limit])
        completeness = ObservationCompleteness.PARTIAL if total > limit else ObservationCompleteness.COMPLETE
        status = (
            ObservationBatchStatus.AVAILABLE if observations
            else ObservationBatchStatus.EMPTY
        )
        if observations and all(item.status == "unknown" for item in observations):
            status = ObservationBatchStatus.UNKNOWN
        return ObservationBatch(
            status=status,
            observations=observations,
            source_version=source_version,
            read_at=read_at,
            completeness=completeness,
            next_cursor=str(limit) if total > limit else None,
            diagnostics=("platform_state_observations_truncated",) if total > limit else (),
        )


class WorkspaceMissionObservationAdapter:
    """Read canonical mission pages and their bounded workspace event timelines."""

    def __init__(
        self,
        mission_store: Any,
        *,
        workspace_id: str,
        timeout_seconds: float = 8.0,
    ) -> None:
        workspace = str(workspace_id or "").strip()
        if not workspace or len(workspace) > 256:
            raise ValueError("trusted_workspace_id_required")
        if not callable(getattr(mission_store, "list_workspace_missions", None)) or not callable(
            getattr(mission_store, "list_events", None)
        ):
            raise ValueError("canonical_mission_runtime_store_required")
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)) or not 0.1 <= timeout_seconds <= 30:
            raise ValueError("mission_observation_timeout_out_of_range")
        self._store = mission_store
        self._workspace_id = workspace
        self._timeout_seconds = float(timeout_seconds)

    async def read(
        self,
        scope: SupervisorScope,
        *,
        offset: int = 0,
        mission_limit: int = 10,
        event_limit_per_mission: int = 25,
        now: datetime | None = None,
    ) -> ObservationBatch:
        if not isinstance(scope, SupervisorScope) or scope.scope_type is not ScopeType.WORKSPACE or scope.scope_id != self._workspace_id:
            raise ValueError("mission_observation_scope_mismatch")
        if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= 100_000:
            raise ValueError("mission_observation_offset_out_of_range")
        if isinstance(mission_limit, bool) or not isinstance(mission_limit, int) or not 1 <= mission_limit <= 25:
            raise ValueError("mission_observation_mission_limit_out_of_range")
        if isinstance(event_limit_per_mission, bool) or not isinstance(event_limit_per_mission, int) or not 1 <= event_limit_per_mission <= 100:
            raise ValueError("mission_observation_event_limit_out_of_range")
        read_at = now or datetime.now(timezone.utc)
        if read_at.tzinfo is None:
            raise ValueError("mission_observation_read_time_must_be_aware")
        try:
            page = await asyncio.wait_for(
                self._store.list_workspace_missions(
                    workspace_id=self._workspace_id, limit=mission_limit, offset=offset,
                ),
                timeout=self._timeout_seconds,
            )
        except asyncio.TimeoutError:
            return _failed_batch(ObservationBatchStatus.UNAVAILABLE, read_at=read_at, diagnostic="workspace_mission_page_timeout")
        except Exception:
            return _failed_batch(ObservationBatchStatus.UNAVAILABLE, read_at=read_at, diagnostic="workspace_mission_page_read_failed")
        if not isinstance(page, Mapping) or not isinstance(page.get("missions"), list):
            return _failed_batch(ObservationBatchStatus.FAILED, read_at=read_at, diagnostic="workspace_mission_page_contract_invalid", quarantined_count=1)

        missions = page["missions"]
        if len(missions) > mission_limit:
            return _failed_batch(ObservationBatchStatus.FAILED, read_at=read_at, diagnostic="workspace_mission_page_limit_exceeded", quarantined_count=1)
        next_offset = page.get("next_offset")
        has_more = page.get("has_more") is True
        if has_more and (
            isinstance(next_offset, bool) or not isinstance(next_offset, int)
            or next_offset != offset + mission_limit
        ):
            return _failed_batch(ObservationBatchStatus.FAILED, read_at=read_at, diagnostic="workspace_mission_cursor_invalid", quarantined_count=1)

        result_scope = SupervisorScope(ScopeType.WORKSPACE, self._workspace_id)
        observations: list[NormalizedObservation] = []
        diagnostics: list[str] = []
        quarantined = 0
        mission_rows: list[Mapping[str, Any]] = []
        seen_missions: set[str] = set()
        for row in missions:
            if not isinstance(row, Mapping):
                quarantined += 1
                diagnostics.append("workspace_mission_row_invalid")
                continue
            mission_id = str(row.get("mission_id") or "").strip()
            if (
                not mission_id or row.get("scope_type") != "workspace"
                or str(row.get("workspace_id") or "") != self._workspace_id
                or mission_id in seen_missions
            ):
                quarantined += 1
                diagnostics.append("workspace_mission_scope_or_identity_invalid")
                continue
            seen_missions.add(mission_id)
            mission_rows.append(row)
            updated_at = _aware_datetime(row.get("updated_at") or row.get("created_at"))
            version = row.get("version")
            if isinstance(version, bool) or not isinstance(version, int) or version < 0:
                quarantined += 1
                diagnostics.append("workspace_mission_version_invalid")
                continue
            observations.append(NormalizedObservation(
                observation_id="mission:" + _stable_id(self._workspace_id, mission_id, str(version))[:48],
                scope=result_scope,
                source_scope=result_scope,
                source_type="director_mission_snapshot",
                source_id=mission_id,
                source_version=f"mission-version:{version}",
                observed_at=updated_at,
                read_at=read_at,
                status=ObservationBatchStatus.AVAILABLE.value if updated_at else ObservationBatchStatus.UNKNOWN.value,
                source_status=str(row.get("status") or "unknown"),
                producer_id="director-mission-runtime-store",
                contract_name="director_mission_snapshot/v1",
                provenance=ObservationProvenance.NOT_APPLICABLE_BY_CONTRACT,
                evidence_refs=(mission_id,),
                attributes=_safe_attributes({
                    "plan_id": row.get("plan_id"),
                    "status": row.get("status"),
                    "phase": row.get("phase"),
                    "version": version,
                    "task_count": len(row.get("task_ids") or []) if isinstance(row.get("task_ids"), list) else None,
                }, ("plan_id", "status", "phase", "version", "task_count")),
                reason_code="workspace_mission_timestamp_missing" if updated_at is None else None,
            ))

        async def read_events(mission: Mapping[str, Any]):
            mission_id = str(mission["mission_id"])
            try:
                events = await self._store.list_events(
                    mission_id=mission_id,
                    scope_type="workspace",
                    workspace_id=self._workspace_id,
                    limit=event_limit_per_mission,
                )
                if not isinstance(events, list):
                    return mission_id, None, "workspace_mission_event_result_invalid"
                return mission_id, events, None
            except Exception:
                return mission_id, None, "workspace_mission_event_read_failed"

        try:
            event_pages = await asyncio.wait_for(
                asyncio.gather(*(read_events(row) for row in mission_rows)),
                timeout=self._timeout_seconds,
            )
        except asyncio.TimeoutError:
            event_pages = []
            diagnostics.append("workspace_mission_event_reads_timed_out")
        except Exception:
            event_pages = []
            diagnostics.append("workspace_mission_event_reads_failed")

        mission_versions = {
            str(row["mission_id"]): int(row["version"])
            for row in mission_rows
            if isinstance(row.get("version"), int) and not isinstance(row.get("version"), bool)
        }
        partial_history = bool(has_more)
        for mission_id, events, error in event_pages:
            if error:
                partial_history = True
                diagnostics.append(error)
                continue
            if len(events) == event_limit_per_mission:
                partial_history = True
                diagnostics.append("workspace_mission_event_page_capped")
            if mission_versions.get(mission_id, 0) > len(events):
                partial_history = True
                diagnostics.append("workspace_mission_event_history_incomplete")
            seen_event_ids: set[str] = set()
            for event in events:
                if not isinstance(event, Mapping):
                    quarantined += 1
                    diagnostics.append("workspace_mission_event_row_invalid")
                    continue
                event_id = str(event.get("event_id") or event.get("id") or "").strip()
                sequence = event.get("sequence_number")
                if (
                    not event_id
                    or event_id in seen_event_ids
                    or str(event.get("mission_id") or "") != mission_id
                    or event.get("scope_type") != "workspace"
                    or str(event.get("workspace_id") or "") != self._workspace_id
                    or isinstance(sequence, bool)
                    or not isinstance(sequence, int)
                    or sequence < 1
                ):
                    quarantined += 1
                    diagnostics.append("workspace_mission_event_scope_or_identity_invalid")
                    continue
                seen_event_ids.add(event_id)
                occurred_at = _aware_datetime(event.get("occurred_at") or event.get("created_at") or event.get("timestamp"))
                refs_raw = event.get("evidence_refs")
                refs = tuple(filter(None, (_evidence_ref(item) for item in refs_raw)))[:10] if isinstance(refs_raw, list) else ()
                observations.append(NormalizedObservation(
                    observation_id="mission-event:" + _stable_id(self._workspace_id, mission_id, event_id)[:48],
                    scope=result_scope,
                    source_scope=result_scope,
                    source_type="director_mission_event",
                    source_id=event_id,
                    source_version=f"mission:{mission_id}:sequence:{sequence}",
                    observed_at=occurred_at,
                    read_at=read_at,
                    status=ObservationBatchStatus.AVAILABLE.value if occurred_at else ObservationBatchStatus.UNKNOWN.value,
                    source_status=str(event.get("event_type") or "unknown"),
                    producer_id="director-mission-runtime-store",
                    contract_name="director_mission_event/v1",
                    provenance=ObservationProvenance.NOT_APPLICABLE_BY_CONTRACT,
                    evidence_refs=refs or (event_id,),
                    correlation_id=str(event.get("correlation_id"))[:160] if event.get("correlation_id") else None,
                    actor_id=str(event.get("actor_id"))[:160] if event.get("actor_id") else None,
                    attributes=_safe_attributes({
                        "mission_id": mission_id,
                        "event_type": event.get("event_type"),
                        "sequence_number": sequence,
                        "actor_type": event.get("actor_type"),
                        "task_id": event.get("task_id"),
                    }, ("mission_id", "event_type", "sequence_number", "actor_type", "task_id")),
                    reason_code="workspace_mission_event_timestamp_missing" if occurred_at is None else None,
                ))

        if len(observations) > 500:
            observations = observations[:500]
            partial_history = True
            diagnostics.append("workspace_mission_observation_batch_capped")
        if not observations and not missions and not has_more and not diagnostics:
            status = ObservationBatchStatus.EMPTY
        elif observations:
            status = ObservationBatchStatus.AVAILABLE
        else:
            status = ObservationBatchStatus.UNKNOWN if quarantined else ObservationBatchStatus.UNAVAILABLE
        return ObservationBatch(
            status=status,
            observations=tuple(observations),
            source_version=f"workspace-mission-page:{offset}:{len(missions)}",
            read_at=read_at,
            completeness=ObservationCompleteness.PARTIAL if partial_history or quarantined or diagnostics else ObservationCompleteness.COMPLETE,
            next_cursor=str(next_offset) if has_more else None,
            diagnostics=tuple(dict.fromkeys(diagnostics)),
            quarantined_count=quarantined,
        )


class TenantFacebookHealthObservationAdapter:
    """Verify signed Facebook health events and their durable observation/evidence bindings."""

    PRODUCER_ID = "kdo-tenant-health-facebook"
    PRODUCER_CLASS = "tenant_connector_health"
    EVENT_NAME = "connector.health.observed"
    ALLOWED_STATES = frozenset({"healthy", "degraded", "unavailable", "unknown"})

    def __init__(
        self,
        supabase_client: Any,
        *,
        workspace_id: str,
        provenance_verifier: Callable[..., Any] | None,
        max_age_seconds: int = 900,
        query_timeout_seconds: float = 5.0,
        max_records: int = 25,
    ) -> None:
        workspace = str(workspace_id or "").strip()
        if not workspace or len(workspace) > 256:
            raise ValueError("trusted_workspace_id_required")
        if isinstance(max_age_seconds, bool) or not isinstance(max_age_seconds, int) or not 60 <= max_age_seconds <= 86_400:
            raise ValueError("facebook_observation_max_age_out_of_range")
        if isinstance(query_timeout_seconds, bool) or not isinstance(query_timeout_seconds, (int, float)) or not 0.1 <= query_timeout_seconds <= 30:
            raise ValueError("facebook_observation_query_timeout_out_of_range")
        if isinstance(max_records, bool) or not isinstance(max_records, int) or not 1 <= max_records <= 100:
            raise ValueError("facebook_observation_limit_out_of_range")
        if supabase_client is None:
            raise ValueError("explicit_service_role_read_client_required")
        self._client = supabase_client
        self._workspace_id = workspace
        self._verifier = provenance_verifier
        self._max_age_seconds = max_age_seconds
        self._timeout_seconds = float(query_timeout_seconds)
        self._max_records = max_records

    @staticmethod
    def _rows(query: Any) -> list[dict[str, Any]]:
        response = query.execute()
        data = getattr(response, "data", None)
        if data is None:
            return []
        if not isinstance(data, list):
            raise ValueError("supabase_read_result_not_list")
        if any(not isinstance(row, Mapping) for row in data):
            raise ValueError("supabase_read_row_invalid")
        return [dict(row) for row in data]

    def _load_events(self, offset: int, limit: int) -> list[dict[str, Any]]:
        query = (
            self._client.table("events")
            .select("id,event_type,payload,workspace_id,brand_id,correlation_id,created_at,provenance_envelope")
            .eq("event_type", self.EVENT_NAME)
            .eq("workspace_id", self._workspace_id)
            .order("created_at", desc=True)
            .range(offset, offset + limit)
        )
        return self._rows(query)

    def _load_observation(self, observation_id: str) -> dict[str, Any] | None:
        rows = self._rows(
            self._client.table("connector_health_observations")
            .select("id,workspace_id,connection_id,connector_key,observed_at,health_state,evidence_ref")
            .eq("id", observation_id)
            .eq("workspace_id", self._workspace_id)
            .limit(2)
        )
        if len(rows) > 1:
            raise ValueError("connector_health_observation_ambiguous")
        return rows[0] if rows else None

    def _load_evidence(self, evidence_id: str) -> dict[str, Any] | None:
        rows = self._rows(
            self._client.table("integration_evidence")
            .select("evidence_id,workspace_id,connection_id,connector_key,event_type,occurred_at,outcome,reason_codes,action,correlation_id,actor,provider,connector_version,payload_fingerprint,metadata,previous_hash,evidence_hash,sequence_no")
            .eq("evidence_id", evidence_id)
            .eq("workspace_id", self._workspace_id)
            .limit(2)
        )
        if len(rows) > 1:
            raise ValueError("integration_evidence_ambiguous")
        return rows[0] if rows else None

    def _load_previous_evidence(
        self, *, workspace_id: str, connection_id: str, sequence_no: int,
    ) -> dict[str, Any] | None:
        if sequence_no <= 1:
            return None
        rows = self._rows(
            self._client.table("integration_evidence")
            .select("evidence_id,workspace_id,connection_id,sequence_no,evidence_hash")
            .eq("workspace_id", workspace_id)
            .eq("connection_id", connection_id)
            .eq("sequence_no", sequence_no - 1)
            .limit(2)
        )
        if len(rows) > 1:
            raise ValueError("integration_evidence_predecessor_ambiguous")
        return rows[0] if rows else None

    @staticmethod
    def _mapping(value: Any) -> Mapping[str, Any] | None:
        if isinstance(value, Mapping):
            return value
        if isinstance(value, str):
            try:
                decoded = json.loads(value)
            except (TypeError, ValueError):
                return None
            return decoded if isinstance(decoded, Mapping) else None
        return None

    def _verify_event(
        self,
        event: Mapping[str, Any],
        *,
        read_at: datetime,
    ) -> tuple[NormalizedObservation | None, str | None, bool]:
        event_id = str(event.get("id") or "").strip()
        brand_id = str(event.get("brand_id") or "").strip()
        if (
            not event_id or len(event_id) > 160
            or event.get("event_type") != self.EVENT_NAME
            or str(event.get("workspace_id") or "") != self._workspace_id
            or not brand_id
        ):
            return None, "facebook_event_scope_or_identity_invalid", True
        payload = self._mapping(event.get("payload"))
        envelope = self._mapping(event.get("provenance_envelope"))
        if payload is None or envelope is None or self._verifier is None:
            return None, "facebook_signed_event_or_verifier_missing", True
        try:
            verified = self._verifier(
                envelope,
                event_id=event_id,
                event_name=self.EVENT_NAME,
                workspace_id=self._workspace_id,
                brand_id=brand_id,
                payload=payload,
            )
        except Exception:
            return None, "facebook_event_provenance_invalid", True
        producer = getattr(verified, "producer", None)
        if (
            getattr(producer, "producer_id", None) != self.PRODUCER_ID
            or getattr(producer, "producer_class", None) != self.PRODUCER_CLASS
            or getattr(verified, "workspace_id", None) != self._workspace_id
            or getattr(verified, "brand_id", None) != brand_id
        ):
            return None, "facebook_event_producer_identity_invalid", True

        nerve = self._mapping(payload.get("_nerve"))
        required = (
            "connection_id", "social_account_id", "observation_id", "evidence_id",
            "evidence_hash", "observed_at", "connector_version",
        )
        if (
            nerve is None
            or nerve.get("event_id") != event_id
            or nerve.get("event_name") != self.EVENT_NAME
            or nerve.get("workspace_id") != self._workspace_id
            or nerve.get("brand_id") != brand_id
            or payload.get("workspace_id") != self._workspace_id
            or payload.get("brand_id") != brand_id
            or any(not isinstance(payload.get(name), str) or not payload[name].strip() for name in required)
            or payload.get("connector_key") != "facebook"
            or payload.get("provider") not in {"facebook", "meta"}
            or payload.get("service") != f"facebook:{payload.get('connection_id')}"
            or payload.get("status") not in self.ALLOWED_STATES
            or payload.get("health_state") != payload.get("status")
        ):
            return None, "facebook_event_payload_contract_invalid", True

        evidence_hash = str(payload["evidence_hash"]).lower()
        if len(evidence_hash) != 64 or any(ch not in "0123456789abcdef" for ch in evidence_hash):
            return None, "facebook_event_evidence_hash_invalid", True
        observed_at = _aware_datetime(payload.get("observed_at"))
        if observed_at is None:
            return None, "facebook_event_observed_at_invalid", True

        observation = self._load_observation(str(payload["observation_id"]))
        evidence = self._load_evidence(str(payload["evidence_id"]))
        if observation is None or evidence is None:
            return None, "facebook_event_receipt_missing", True
        metadata = self._mapping(evidence.get("metadata"))
        if metadata is None:
            return None, "facebook_event_evidence_metadata_invalid", True
        connection_id = str(payload["connection_id"])
        account_id = str(payload["social_account_id"])
        health_state = str(payload["health_state"])
        if (
            observation.get("id") != payload["observation_id"]
            or observation.get("workspace_id") != self._workspace_id
            or observation.get("connection_id") != connection_id
            or observation.get("connector_key") != "facebook"
            or observation.get("evidence_ref") != payload["evidence_id"]
            or observation.get("health_state") != health_state
            or _aware_datetime(observation.get("observed_at")) != observed_at
            or evidence.get("evidence_id") != payload["evidence_id"]
            or _aware_datetime(evidence.get("occurred_at")) != observed_at
            or evidence.get("workspace_id") != self._workspace_id
            or evidence.get("connection_id") != connection_id
            or evidence.get("connector_key") != "facebook"
            or evidence.get("event_type") != self.EVENT_NAME
            or evidence.get("outcome") != health_state
            or evidence.get("provider") != payload["provider"]
            or evidence.get("connector_version") != payload["connector_version"]
            or str(evidence.get("evidence_hash") or "").strip() != evidence_hash
            or metadata.get("brand_id") != brand_id
            or metadata.get("social_account_id") != account_id
            or str(event.get("correlation_id") or "") != str(payload["evidence_id"])
        ):
            return None, "facebook_event_receipt_binding_mismatch", True

        sequence = evidence.get("sequence_no")
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 1:
            return None, "facebook_event_evidence_sequence_invalid", True
        reason_codes = evidence.get("reason_codes") or []
        if isinstance(reason_codes, str):
            try:
                reason_codes = json.loads(reason_codes)
            except (TypeError, ValueError):
                return None, "facebook_event_evidence_reason_codes_invalid", True
        if not isinstance(reason_codes, list) or any(not isinstance(item, str) for item in reason_codes):
            return None, "facebook_event_evidence_reason_codes_invalid", True
        try:
            from services.v69_integration_evidence import IntegrationEvidence, compute_evidence_hash
            evidence_record = IntegrationEvidence(
                evidence_id=str(evidence.get("evidence_id") or ""),
                workspace_id=str(evidence.get("workspace_id") or ""),
                connection_id=str(evidence.get("connection_id") or ""),
                connector_key=str(evidence.get("connector_key") or ""),
                event_type=str(evidence.get("event_type") or ""),
                occurred_at=_aware_datetime(evidence.get("occurred_at")),
                outcome=str(evidence.get("outcome") or ""),
                reason_codes=tuple(reason_codes),
                action=str(evidence.get("action") or ""),
                correlation_id=evidence.get("correlation_id"),
                actor=str(evidence.get("actor") or "system"),
                provider=str(evidence.get("provider") or ""),
                connector_version=str(evidence.get("connector_version") or ""),
                payload_fingerprint=str(evidence.get("payload_fingerprint") or "").strip(),
                metadata=metadata,
                previous_hash=str(evidence.get("previous_hash") or "").strip(),
                evidence_hash=str(evidence.get("evidence_hash") or "").strip(),
            )
            recomputed_hash = compute_evidence_hash(evidence_record)
        except Exception:
            return None, "facebook_event_evidence_record_invalid", True
        if recomputed_hash != evidence_hash:
            return None, "facebook_event_evidence_hash_recomputation_mismatch", True
        previous_hash = str(evidence.get("previous_hash") or "").strip()
        if sequence == 1:
            if previous_hash:
                return None, "facebook_event_evidence_genesis_hash_invalid", True
        else:
            previous = self._load_previous_evidence(
                workspace_id=self._workspace_id,
                connection_id=connection_id,
                sequence_no=sequence,
            )
            if (
                previous is None
                or previous.get("workspace_id") != self._workspace_id
                or previous.get("connection_id") != connection_id
                or previous.get("sequence_no") != sequence - 1
                or str(previous.get("evidence_hash") or "").strip() != previous_hash
            ):
                return None, "facebook_event_evidence_chain_link_invalid", True
        age = (read_at - observed_at).total_seconds()
        if age < -30:
            return None, "facebook_event_observation_from_future", True
        status = ObservationBatchStatus.STALE.value if age > self._max_age_seconds else (
            ObservationBatchStatus.UNKNOWN.value if health_state == "unknown" else ObservationBatchStatus.AVAILABLE.value
        )
        scope = SupervisorScope(ScopeType.WORKSPACE, self._workspace_id)
        observation_record = NormalizedObservation(
            observation_id="facebook-health:" + _stable_id(self._workspace_id, event_id, evidence_hash)[:48],
            scope=scope,
            source_scope=scope,
            source_type="tenant_facebook_health",
            source_id=event_id,
            source_version=f"connector:{payload['connector_version']}:sequence:{sequence}:hash:{evidence_hash}",
            observed_at=observed_at,
            read_at=read_at,
            status=status,
            source_status=health_state,
            producer_id=self.PRODUCER_ID,
            contract_name="tenant_facebook_health_signed_receipt/v1",
            provenance=ObservationProvenance.VERIFIED,
            evidence_refs=(str(payload["evidence_id"]), str(payload["observation_id"]), event_id),
            correlation_id=str(event.get("correlation_id") or "") or None,
            actor_id=getattr(getattr(verified, "actor", None), "subject_id", None),
            attributes=_safe_attributes({
                "brand_id": brand_id,
                "connection_id": connection_id,
                "social_account_id": account_id,
                "connector_key": "facebook",
                "provider": payload["provider"],
                "connector_version": payload["connector_version"],
                "health_state": health_state,
            }, ("brand_id", "connection_id", "social_account_id", "connector_key", "provider", "connector_version", "health_state")),
            reason_code="facebook_health_observation_stale" if status == ObservationBatchStatus.STALE.value else None,
        )
        return observation_record, None, False

    async def read(
        self,
        scope: SupervisorScope,
        *,
        offset: int = 0,
        now: datetime | None = None,
    ) -> ObservationBatch:
        if not isinstance(scope, SupervisorScope) or scope.scope_type is not ScopeType.WORKSPACE or scope.scope_id != self._workspace_id:
            raise ValueError("facebook_observation_scope_mismatch")
        if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= 100_000:
            raise ValueError("facebook_observation_offset_out_of_range")
        read_at = now or datetime.now(timezone.utc)
        if read_at.tzinfo is None:
            raise ValueError("facebook_observation_read_time_must_be_aware")
        if self._verifier is None:
            return _failed_batch(
                ObservationBatchStatus.UNAVAILABLE,
                read_at=read_at,
                diagnostic="facebook_provenance_verifier_not_configured",
            )
        try:
            events = await asyncio.wait_for(
                asyncio.to_thread(self._load_events, offset, self._max_records),
                timeout=self._timeout_seconds,
            )
        except asyncio.TimeoutError:
            return _failed_batch(ObservationBatchStatus.UNAVAILABLE, read_at=read_at, diagnostic="facebook_event_read_timeout")
        except Exception:
            return _failed_batch(ObservationBatchStatus.UNAVAILABLE, read_at=read_at, diagnostic="facebook_event_read_failed")
        has_more = len(events) > self._max_records
        if has_more:
            events = events[:self._max_records]
        semaphore = asyncio.Semaphore(4)

        async def verify_one(event: Mapping[str, Any]):
            async with semaphore:
                try:
                    return await asyncio.wait_for(
                        asyncio.to_thread(self._verify_event, event, read_at=read_at),
                        timeout=self._timeout_seconds,
                    )
                except asyncio.TimeoutError:
                    return None, "facebook_receipt_verification_timeout", True
                except Exception:
                    return None, "facebook_receipt_verification_failed", True

        verified_results = await asyncio.gather(*(verify_one(event) for event in events))
        observations = tuple(item for item, _diagnostic, _quarantined in verified_results if item is not None)
        diagnostics = tuple(dict.fromkeys(
            diagnostic for _item, diagnostic, _quarantined in verified_results if diagnostic
        ))[:20]
        quarantined = sum(1 for _item, _diagnostic, is_quarantined in verified_results if is_quarantined)
        if not events:
            status = ObservationBatchStatus.EMPTY
        elif observations:
            status = ObservationBatchStatus.AVAILABLE
        else:
            status = ObservationBatchStatus.UNKNOWN
        completeness = (
            ObservationCompleteness.PARTIAL
            if has_more or quarantined or diagnostics
            else ObservationCompleteness.COMPLETE
        )
        return ObservationBatch(
            status=status,
            observations=observations,
            source_version=f"facebook-events-offset:{offset}:count:{len(events)}",
            read_at=read_at,
            completeness=completeness,
            next_cursor=str(offset + self._max_records) if has_more else None,
            diagnostics=diagnostics,
            quarantined_count=quarantined,
        )
