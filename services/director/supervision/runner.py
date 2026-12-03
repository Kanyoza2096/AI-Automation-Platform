"""Bounded, advisory-only Persistent Director observation-cycle runner.

The platform-scoped runner is invoked once from the existing Director main
loop behind a default-off feature flag. It creates no task, worker, scheduler,
event subscription, workspace enumeration, mission admission or execution
path. Workspace-scoped adapters remain callable but are not scheduled by the
current platform-only loop integration.
"""
from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from .contracts import AssessmentStatus, ScopeType, SupervisorIdentity
from .coordinator import PersistentSupervisionCoordinator
from .observation_adapters import (
    ObservationBatch,
    ObservationBatchStatus,
    ObservationCompleteness,
    ObservationProvenance,
    PlatformStateObservationAdapter,
    TenantFacebookHealthObservationAdapter,
    WorkspaceMissionObservationAdapter,
)
from .store import PersistentSupervisorStore


class PersistentSupervisionRunnerError(RuntimeError):
    """A bounded supervisory cycle could not proceed safely."""


class PersistentSupervisionCycleRunner:
    """Read trusted sources and persist one advisory-only evidence checkpoint.

    The source adapters are injected explicitly. Platform scope may read only
    Platform State. Workspace scope may read only the exact workspace mission
    store and/or that workspace's signed Facebook health records.
    """

    def __init__(
        self,
        *,
        store: PersistentSupervisorStore,
        platform_state: PlatformStateObservationAdapter | None = None,
        workspace_missions: WorkspaceMissionObservationAdapter | None = None,
        facebook_health: TenantFacebookHealthObservationAdapter | None = None,
        coordinator: PersistentSupervisionCoordinator | None = None,
        read_timeout_seconds: float = 12.0,
        cycle_window_seconds: int = 60,
        max_running_seconds: int = 90,
        max_receipts: int = 100,
    ) -> None:
        if not callable(getattr(store, "load_state", None)):
            raise ValueError("persistent_supervisor_store_required")
        if (
            isinstance(read_timeout_seconds, bool)
            or not isinstance(read_timeout_seconds, (int, float))
            or not 0.1 <= read_timeout_seconds <= 60.0
        ):
            raise ValueError("read_timeout_seconds_out_of_range")
        if (
            isinstance(cycle_window_seconds, bool)
            or not isinstance(cycle_window_seconds, int)
            or not 10 <= cycle_window_seconds <= 3600
        ):
            raise ValueError("cycle_window_seconds_out_of_range")
        if (
            isinstance(max_running_seconds, bool)
            or not isinstance(max_running_seconds, int)
            or not 15 <= max_running_seconds <= 3600
        ):
            raise ValueError("max_running_seconds_out_of_range")
        if (
            isinstance(max_receipts, bool)
            or not isinstance(max_receipts, int)
            or not 1 <= max_receipts <= 100
        ):
            raise ValueError("max_receipts_out_of_range")
        self._store = store
        self._platform_state = platform_state
        self._workspace_missions = workspace_missions
        self._facebook_health = facebook_health
        self._coordinator = coordinator or PersistentSupervisionCoordinator(store)
        self._read_timeout_seconds = float(read_timeout_seconds)
        self._cycle_window_seconds = int(cycle_window_seconds)
        self._max_running_seconds = max_running_seconds
        self._max_receipts = int(max_receipts)

    @staticmethod
    def _cycle_identity(identity: SupervisorIdentity, read_at: datetime, window_seconds: int) -> tuple[str, str]:
        window = int(read_at.timestamp()) // window_seconds
        material = "|".join((
            "persistent-supervision-cycle/v1",
            identity.supervisor_id,
            identity.scope.scope_type.value,
            identity.scope.scope_id,
            identity.policy_version,
            str(window),
        )).encode("utf-8")
        digest = hashlib.sha256(material).hexdigest()
        return f"supervisor-cycle:{digest}", f"supervisor-cycle:{digest}"

    @staticmethod
    def _batch_failure(read_at: datetime, source: str) -> ObservationBatch:
        from .observation_adapters import (
            ObservationBatch,
            ObservationBatchStatus,
            ObservationCompleteness,
        )
        return ObservationBatch(
            status=ObservationBatchStatus.UNAVAILABLE,
            observations=(),
            source_version="unavailable",
            read_at=read_at,
            completeness=ObservationCompleteness.UNKNOWN,
            diagnostics=(f"{source}_read_failed_or_timed_out",),
        )

    async def _read_one(
        self,
        *,
        source: str,
        adapter: Any,
        identity: SupervisorIdentity,
        read_at: datetime,
    ) -> ObservationBatch:
        if adapter is None:
            return self._batch_failure(read_at, source)
        read = getattr(adapter, "read", None)
        if not callable(read):
            return self._batch_failure(read_at, source)

        async def invoke() -> ObservationBatch:
            if source == "platform_state":
                return await read(identity.scope, limit=min(self._max_receipts, 100), now=read_at)
            if source == "workspace_missions":
                return await read(
                    identity.scope,
                    mission_limit=10,
                    event_limit_per_mission=8,
                    now=read_at,
                )
            if source == "facebook_health":
                return await read(identity.scope, offset=0, now=read_at)
            raise PersistentSupervisionRunnerError("unsupported_observation_source")

        try:
            batch = await asyncio.wait_for(invoke(), timeout=self._read_timeout_seconds)
        except Exception:
            return self._batch_failure(read_at, source)
        if not isinstance(batch, ObservationBatch):
            return self._batch_failure(read_at, source)
        return batch

    @staticmethod
    def _assessment_status(
        batches: Mapping[str, ObservationBatch],
        receipts: tuple[Any, ...],
    ) -> AssessmentStatus:
        if not batches:
            return AssessmentStatus.UNAVAILABLE
        statuses = tuple(batch.status for batch in batches.values())
        if all(status is ObservationBatchStatus.FAILED for status in statuses):
            return AssessmentStatus.FAILED
        if all(status is ObservationBatchStatus.UNAVAILABLE for status in statuses):
            return AssessmentStatus.UNAVAILABLE
        if all(status in {ObservationBatchStatus.UNKNOWN, ObservationBatchStatus.EMPTY} for status in statuses):
            return AssessmentStatus.UNKNOWN

        # A successful empty read is distinct from a failed/unavailable read,
        # but it is not evidence that the source is fully observed. Any empty
        # source therefore prevents a COMPLETE multi-source assessment.
        complete = all(
            batch.status is ObservationBatchStatus.AVAILABLE
            and batch.completeness is ObservationCompleteness.COMPLETE
            and batch.quarantined_count == 0
            and all(
                observation.status == ObservationBatchStatus.AVAILABLE.value
                for observation in batch.observations
            )
            for batch in batches.values()
        )
        if complete:
            return AssessmentStatus.COMPLETE
        if receipts or any(batch.observations for batch in batches.values()):
            return AssessmentStatus.PARTIAL
        return AssessmentStatus.UNKNOWN

    @staticmethod
    def _safe_code(value: str, *, limit: int = 120) -> str:
        normalized = "".join(char if char.isalnum() or char in "._-" else "_" for char in str(value))
        return (normalized[:limit] or "source_unknown")

    def _summary(
        self,
        batches: Mapping[str, ObservationBatch],
        *,
        cycle_id: str,
    ) -> tuple[tuple[Any, ...], AssessmentStatus, tuple[str, ...], tuple[str, ...], dict[str, str]]:
        receipts: list[Any] = []
        reason_codes: list[str] = []
        unknowns: list[str] = []
        source_cursors: dict[str, str] = {}
        receipt_ids: set[str] = set()

        for source, batch in batches.items():
            reason_codes.append(self._safe_code(f"{source}.{batch.status.value}"))
            source_cursors[source] = self._safe_code(batch.source_version, limit=512)
            if batch.completeness is not ObservationCompleteness.COMPLETE:
                unknowns.append(self._safe_code(f"{source}.history_{batch.completeness.value}"))
            if batch.status is ObservationBatchStatus.EMPTY:
                unknowns.append(self._safe_code(f"{source}.no_records_returned"))
            if batch.quarantined_count:
                unknowns.append(self._safe_code(f"{source}.quarantined_{batch.quarantined_count}"))
            for diagnostic in batch.diagnostics:
                reason_codes.append(self._safe_code(f"{source}.{diagnostic}"))

            for observation in batch.observations:
                if observation.status != ObservationBatchStatus.AVAILABLE.value:
                    unknowns.append(self._safe_code(
                        f"{source}.{observation.status}.{observation.source_type}"
                    ))
                if observation.provenance in {
                    ObservationProvenance.INVALID,
                    ObservationProvenance.UNVERIFIED,
                }:
                    unknowns.append(self._safe_code(
                        f"{source}.provenance_{observation.provenance.value}"
                    ))
                receipt = observation.to_receipt(cycle_id=cycle_id)
                if receipt is None:
                    unknowns.append(self._safe_code(f"{source}.observation_time_missing"))
                    continue
                if receipt.observation_id in receipt_ids:
                    unknowns.append(self._safe_code(f"{source}.duplicate_observation_id"))
                    continue
                receipt_ids.add(receipt.observation_id)
                receipts.append(receipt)

        status = self._assessment_status(batches, tuple(receipts))
        if unknowns and status is AssessmentStatus.COMPLETE:
            status = AssessmentStatus.PARTIAL
        if len(receipts) > self._max_receipts:
            receipts = receipts[:self._max_receipts]
            status = AssessmentStatus.PARTIAL
            unknowns.append("observation_receipt_batch_capped")
        return (
            tuple(receipts),
            status,
            tuple(dict.fromkeys(reason_codes))[:40],
            tuple(dict.fromkeys(unknowns))[:40],
            source_cursors,
        )

    @staticmethod
    def _aware_timestamp(value: Any) -> datetime | None:
        if isinstance(value, datetime):
            return value if value.tzinfo is not None and value.utcoffset() is not None else None
        if not isinstance(value, str) or not value.strip():
            return None
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo is not None and parsed.utcoffset() is not None else None

    async def _fence_interrupted_cycle(
        self,
        *,
        identity: SupervisorIdentity,
        aggregate: Mapping[str, Any],
        state: Mapping[str, Any],
        read_at: datetime,
    ) -> dict[str, Any] | None:
        """Never replay an existing cycle; fence only a provably stale reservation."""
        status = str(aggregate.get("status") or "").strip().lower()
        if status == "outcome_unknown":
            return {
                "status": "outcome_unknown",
                "cycle_id": aggregate.get("last_cycle_id"),
                "reason_code": "operator_reconciliation_required",
                "side_effects": False,
                "provider_replay_performed": False,
            }
        if status != "running":
            return None

        cycle = state.get("cycle")
        cycle_id = aggregate.get("last_cycle_id")
        version = aggregate.get("version")
        if (
            not isinstance(cycle, Mapping)
            or not isinstance(cycle_id, str)
            or not cycle_id.strip()
            or cycle.get("cycle_id") != cycle_id
            or cycle.get("status") != "running"
            or isinstance(version, bool)
            or not isinstance(version, int)
            or version < 1
            or cycle.get("reserved_version") != version
        ):
            raise PersistentSupervisionRunnerError("running_supervisor_cycle_state_inconsistent")

        started_at = self._aware_timestamp(cycle.get("started_at"))
        if started_at is None:
            raise PersistentSupervisionRunnerError("running_supervisor_cycle_start_time_unavailable")
        age_seconds = (read_at - started_at.astimezone(timezone.utc)).total_seconds()
        if age_seconds < -30:
            raise PersistentSupervisionRunnerError("running_supervisor_cycle_start_time_in_future")
        if age_seconds <= self._max_running_seconds:
            return {
                "status": "running",
                "cycle_id": cycle_id,
                "age_seconds": max(0, round(age_seconds, 2)),
                "reason_code": "supervisor_cycle_still_within_runtime_budget",
                "side_effects": False,
                "provider_replay_performed": False,
            }

        mark_unknown = getattr(self._store, "mark_cycle_unknown", None)
        if not callable(mark_unknown):
            raise PersistentSupervisionRunnerError("supervisor_unknown_transition_unavailable")
        try:
            result = await asyncio.wait_for(
                mark_unknown(
                    identity=identity,
                    cycle_id=cycle_id,
                    expected_version=version,
                    reason_code="supervisor_cycle_runtime_budget_expired",
                ),
                timeout=self._read_timeout_seconds,
            )
        except Exception as exc:
            raise PersistentSupervisionRunnerError(
                "stale_supervisor_cycle_could_not_be_fenced"
            ) from exc
        if (
            not isinstance(result, Mapping)
            or result.get("status") != "outcome_unknown"
            or result.get("cycle_id") != cycle_id
        ):
            raise PersistentSupervisionRunnerError("stale_supervisor_cycle_fence_unconfirmed")
        return {
            **dict(result),
            "reason_code": "supervisor_cycle_runtime_budget_expired",
            "side_effects": True,
            "provider_replay_performed": False,
        }

    async def run_cycle(
        self,
        identity: SupervisorIdentity,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Run exactly one bounded read/receipt/assessment commit attempt.

        A deterministic time-window idempotency key makes a repeat within the
        same window safe. Concurrent instances still rely on the database CAS
        reservation. This method never dispatches a mission or invokes a
        provider; any uncertain DB result must be reconciled, not replayed.
        """
        if not isinstance(identity, SupervisorIdentity):
            raise ValueError("supervisor_identity_required")
        read_at = now or datetime.now(timezone.utc)
        if read_at.tzinfo is None or read_at.utcoffset() is None:
            raise ValueError("supervision_cycle_time_must_be_aware")

        cycle_id, idempotency_key = self._cycle_identity(
            identity, read_at, self._cycle_window_seconds,
        )
        try:
            current = await asyncio.wait_for(
                self._store.load_state(
                    identity,
                    transition_offset=0,
                    transition_limit=1,
                    receipt_offset=0,
                    receipt_limit=1,
                ),
                timeout=self._read_timeout_seconds,
            )
        except Exception as exc:
            raise PersistentSupervisionRunnerError(
                "supervisor_state_read_unavailable"
            ) from exc

        aggregate = current.get("aggregate") if isinstance(current, Mapping) else None
        if aggregate is None:
            expected_version = 0
        elif not isinstance(aggregate, Mapping):
            raise PersistentSupervisionRunnerError("supervisor_state_aggregate_invalid")
        else:
            if (
                aggregate.get("supervisor_id") != identity.supervisor_id
                or aggregate.get("scope_type") != identity.scope.scope_type.value
                or aggregate.get("scope_id") != identity.scope.scope_id
                or aggregate.get("policy_version") != identity.policy_version
            ):
                raise PersistentSupervisionRunnerError("supervisor_state_identity_or_policy_mismatch")
            expected_version = aggregate.get("version")
            if (
                isinstance(expected_version, bool)
                or not isinstance(expected_version, int)
                or expected_version < 0
            ):
                raise PersistentSupervisionRunnerError("supervisor_state_version_invalid")
            fenced = await self._fence_interrupted_cycle(
                identity=identity,
                aggregate=aggregate,
                state=current,
                read_at=read_at,
            )
            if fenced is not None:
                return fenced

            # A second Director instance or a restarted process may encounter
            # a cycle already committed in this deterministic window. Do not
            # recollect the same source evidence; return the durable terminal
            # result instead. A mismatched/running record is not silently retried.
            if aggregate.get("last_cycle_id") == cycle_id:
                existing_cycle = current.get("cycle")
                if not isinstance(existing_cycle, Mapping):
                    raise PersistentSupervisionRunnerError(
                        "same_window_supervisor_cycle_record_unavailable"
                    )
                existing_status = str(existing_cycle.get("status") or "").strip().lower()
                if existing_status in {"committed", "failed", "outcome_unknown"}:
                    return {
                        "status": existing_status,
                        "cycle_id": cycle_id,
                        "reason_code": "cycle_window_already_recorded",
                        "side_effects": False,
                        "provider_replay_performed": False,
                        "observation_reads_performed": False,
                    }
                raise PersistentSupervisionRunnerError(
                    "same_window_supervisor_cycle_state_inconsistent"
                )

        if identity.scope.scope_type is ScopeType.PLATFORM:
            source_specs = {
                "platform_state": self._platform_state,
            }
        else:
            source_specs = {
                "workspace_missions": self._workspace_missions,
                "facebook_health": self._facebook_health,
            }

        active_specs = {name: adapter for name, adapter in source_specs.items() if adapter is not None}
        if identity.scope.scope_type is ScopeType.PLATFORM and self._platform_state is None:
            active_specs = {"platform_state": None}
        if identity.scope.scope_type is ScopeType.WORKSPACE and not active_specs:
            active_specs = {"workspace_missions": None}

        names = tuple(active_specs)
        results = await asyncio.gather(*(
            self._read_one(
                source=name, adapter=active_specs[name],
                identity=identity, read_at=read_at,
            )
            for name in names
        ))
        batches = dict(zip(names, results))
        receipts, status, reason_codes, unknowns, source_cursors = self._summary(
            batches, cycle_id=cycle_id,
        )
        return await self._coordinator.commit_observation_batch(
            identity=identity,
            expected_version=expected_version,
            cycle_id=cycle_id,
            idempotency_key=idempotency_key,
            receipts=receipts,
            status=status,
            reason_codes=reason_codes,
            unknowns=unknowns,
            disagreements=(),
            recommendation_refs=(),
            source_cursors=source_cursors,
        )
