"""
Persistent Job Service — Architecture §7-8.

v5.0.1 — ASYNC-NATIVE + HEALTH CHECK FIX:
  - asyncio.Lock replaces threading.Lock
  - All methods async where they touch the lock
  - UnifiedEventBus integration
  - health_check now returns "unknown" (not "degraded") on error
  - All v4.1 features preserved
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from typing import Any, List, Mapping, Optional

from models.automation_job import (
    AutomationJob,
    JobStatus,
    WorkflowType,
    ACTIVE_STATES,
    TERMINAL_STATES,
    ACTIVE_STATUS_VALUES,
)
from core.errors import (
    DatabaseQueryError,
    DuplicateJobError,
    ErrorCode,
)

logger = logging.getLogger("kanyoza.services.job_service")

_MAX_ERROR_FIELD_CHARS = 300


def _bounded_error_fields(exc: BaseException) -> dict[str, Any]:
    """Bounded PostgREST/HTTP error fields that are safe to log.

    postgrest-py's ``APIError`` carries ``message``/``details``/``hint``/``code``.
    ``message`` may echo caller-supplied filter values, so it is
    whitespace-collapsed and length-bounded. ``details`` is deliberately
    reduced to presence and length: PostgREST puts failing row values there
    for constraint/cast errors, which can include content payloads.
    """
    def _clean(value: Any) -> Optional[str]:
        if value is None:
            return None
        text = " ".join(str(value).split())
        return text[:_MAX_ERROR_FIELD_CHARS] if text else None

    raw_details = getattr(exc, "details", None)
    return {
        "error_class": type(exc).__name__,
        "error_code": _clean(getattr(exc, "code", None)),
        "error_message": _clean(getattr(exc, "message", None)) or _clean(exc),
        "error_details_present": raw_details is not None,
        "error_details_length": len(str(raw_details)) if raw_details is not None else 0,
        "error_hint": _clean(getattr(exc, "hint", None)),
    }


class _RecoveryEvidenceError(RuntimeError):
    """A durable evidence surface could not be read; recovery must hold."""

    def __init__(self, surface: str, cause: BaseException) -> None:
        super().__init__(f"{surface} lookup failed: {type(cause).__name__}")
        self.surface = surface
        self.cause = cause


# ═══════════════════════════════════════════════════════════════════════════
# Job identity resolution
# ═══════════════════════════════════════════════════════════════════════════

JOB_IDENTITY_RESOLVED = "resolved"
JOB_IDENTITY_NOT_FOUND = "not_found"
JOB_IDENTITY_AMBIGUOUS = "ambiguous_identity"

# A durable publish handoff records `automation_jobs.id`; workflow callers
# record `automation_jobs.job_id`. Both name the same job.
JOB_IDENTITY_COLUMNS: tuple[str, ...] = ("id", "job_id")


@dataclass(frozen=True)
class AutomationJobResolution:
    """One tenant-scoped automation job resolved by either durable identity."""

    job: Optional[AutomationJob] = None
    reason: str = JOB_IDENTITY_NOT_FOUND
    matched_columns: tuple[str, ...] = ()

    @property
    def resolved(self) -> bool:
        return self.job is not None


# Outcomes of a per-job DELEGATED reconciliation attempt.
DELEGATED_RECONCILED = "reconciled"
DELEGATED_NOT_DELEGATED = "not_delegated"
DELEGATED_NO_PUBLISHED_RECEIPT = "no_published_receipt"
DELEGATED_AMBIGUOUS_RECEIPTS = "ambiguous_published_receipts"
DELEGATED_ACTIVE_OUTBOX = "active_outbox_present"
DELEGATED_MISSING_SCOPE = "missing_scope"
DELEGATED_RECEIPT_REJECTED = "receipt_rejected"


@dataclass(frozen=True)
class DelegatedReconciliation:
    """Result of reconciling one DELEGATED job from its durable outbox."""

    job: Optional[AutomationJob] = None
    reason: str = DELEGATED_NOT_DELEGATED
    detail: str = ""

    @property
    def reconciled(self) -> bool:
        return self.reason == DELEGATED_RECONCILED


# ═══════════════════════════════════════════════════════════════════════════
# Publish receipt attestation (DELEGATED -> PUBLISHED)
# ═══════════════════════════════════════════════════════════════════════════

# The exact shape of a durable publish_outbox receipt at the reconciliation
# boundary. A caller cannot widen or narrow it.
PUBLISH_RECEIPT_FIELDS: frozenset[str] = frozenset({
    "outbox_id",
    "status",
    "platform_post_id",
    "workspace_id",
    "brand_id",
    "idempotency_key",
    "automation_job_id",
})


class PublishReceiptError(ValueError):
    """A durable publish receipt did not attest the requested transition."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


def _receipt_text(receipt: Mapping[str, Any], key: str) -> str:
    value = receipt.get(key)
    if not isinstance(value, str):
        return ""
    return value.strip()


# The scheduler records this exact delegation identity on the source job when
# it hands a scheduled slot to Director. The outbox row's publish key is
# deliberately different (``director-mission-publish:<mission>``), so the job's
# slot key is never compared to the outbox key directly; it is compared to the
# delegation record, which is what proves the mission belongs to this job.
SCHEDULED_DELEGATION_KEY_PREFIX = "scheduled-content:"
DIRECTOR_MISSION_PUBLISH_PREFIX = "director-mission-publish:"


def _director_delegation(job: AutomationJob) -> Optional[Mapping[str, Any]]:
    """Return the scheduler-recorded Director delegation on *job*, if any."""
    result = getattr(job, "result", None)
    if not isinstance(result, Mapping):
        return None
    delegation = result.get("director_delegation")
    return delegation if isinstance(delegation, Mapping) else None


def _validate_job_delegation(job: AutomationJob) -> Mapping[str, Any]:
    """Prove the job's recorded delegation is internally bound to its slot key.

    A DELEGATED job may only be closed by a publish that belongs to the mission
    the scheduler actually handed off. That handoff is recorded on the job as
    ``result.director_delegation`` and its idempotency key is the deterministic
    ``scheduled-content:<job slot key>``. Anything else is not this job's
    delegation and must fail closed rather than close the slot.
    """
    delegation = _director_delegation(job)
    if delegation is None:
        raise PublishReceiptError(
            "job_delegation_missing", "DELEGATED job has no recorded Director delegation"
        )
    job_key = str(job.idempotency_key or "").strip()
    delegation_key = str(delegation.get("idempotency_key") or "").strip()
    if not job_key or delegation_key != SCHEDULED_DELEGATION_KEY_PREFIX + job_key:
        raise PublishReceiptError(
            "job_delegation_idempotency_mismatch",
            "recorded delegation does not derive from this job's slot key",
        )
    if not str(delegation.get("correlation_id") or "").strip():
        raise PublishReceiptError("job_delegation_correlation_missing")
    if not str(delegation.get("request_id") or "").strip():
        raise PublishReceiptError("job_delegation_request_missing")
    return delegation


def validate_publish_receipt(
    job: AutomationJob,
    receipt: Any,
    *,
    post_id: str,
) -> None:
    """Fail closed unless *receipt* binds one confirmed publish to *job*.

    The receipt identifies the durable publish_outbox row; it is not itself
    evidence. `JobService._attest_durable_publish_receipt` re-reads that row and
    proves the row is the handoff for this job's exact mission.
    """
    if not isinstance(receipt, Mapping):
        raise PublishReceiptError("receipt_missing", "DELEGATED job has no publish receipt")
    if set(receipt) != PUBLISH_RECEIPT_FIELDS:
        raise PublishReceiptError(
            "receipt_shape_invalid",
            f"expected {sorted(PUBLISH_RECEIPT_FIELDS)} got {sorted(receipt)}",
        )
    if _receipt_text(receipt, "status") != "published":
        raise PublishReceiptError("receipt_not_published", "receipt status is not published")
    receipt_post_id = _receipt_text(receipt, "platform_post_id")
    if not receipt_post_id:
        raise PublishReceiptError("receipt_post_id_missing", "receipt carries no provider post ID")
    if receipt_post_id != post_id:
        raise PublishReceiptError("receipt_post_id_mismatch", "receipt post ID differs from the transition")
    if not _receipt_text(receipt, "outbox_id"):
        raise PublishReceiptError("receipt_outbox_id_missing")
    workspace_id = str(job.workspace_id or "").strip()
    if not workspace_id or _receipt_text(receipt, "workspace_id") != workspace_id:
        raise PublishReceiptError("receipt_workspace_mismatch")
    brand_id = str(job.brand_id or "").strip()
    if not brand_id or _receipt_text(receipt, "brand_id") != brand_id:
        raise PublishReceiptError("receipt_brand_mismatch")
    if not _receipt_text(receipt, "idempotency_key"):
        raise PublishReceiptError("receipt_idempotency_missing")
    if not str(job.idempotency_key or "").strip():
        raise PublishReceiptError("job_idempotency_missing")
    identities = {str(job.id or "").strip(), str(job.job_id or "").strip()} - {""}
    if not identities or _receipt_text(receipt, "automation_job_id") not in identities:
        raise PublishReceiptError("receipt_job_identity_mismatch")
    # The receipt key is the outbox publish key, not the job slot key. Bind the
    # job to a real, self-consistent Director delegation here; the durable
    # mission/handoff binding is completed against the re-read outbox row.
    _validate_job_delegation(job)


class JobService:
    """Persistent CRUD service for automation jobs — ASYNC-NATIVE.

    v5.0.1: health_check returns "unknown" on error.
    v5.0: asyncio.Lock, async methods, UnifiedEventBus.
    v4.1: RETRY_PENDING → QUEUED (fixed PENDING bug).
    """

    def __init__(self, supabase_client=None, event_bus=None) -> None:
        self._client = supabase_client
        self._event_bus = event_bus
        self._table = "automation_jobs"

        # ✅ Async lock for recovery state
        self._recovery_lock = asyncio.Lock()
        self._recovery_in_progress: set = set()

    # ------------------------------------------------------------------
    # EventBus wiring
    # ------------------------------------------------------------------

    def set_event_bus(self, event_bus) -> None:
        self._event_bus = event_bus
        logger.info("JobService: EventBus wired")

    def set_client(self, client) -> None:
        self._client = client

    async def _emit(self, event_name: str, payload: dict) -> None:
        if not self._event_bus:
            return
        try:
            publish = getattr(self._event_bus, "publish", None)
            if callable(publish):
                bus_loop = getattr(self._event_bus, "_loop", None)
                current_loop = asyncio.get_running_loop()

                # The brand scheduler's legacy sync bridge runs JobService in a
                # worker thread with its own asyncio.run() loop. UnifiedEventBus
                # queues, worker tasks, and persistence acknowledgement futures
                # belong to the application loop that started the bus. Submit
                # publication to that loop rather than awaiting its primitives
                # from the scheduler's temporary loop.
                if bus_loop is not None and bus_loop is not current_loop:
                    if not bus_loop.is_running():
                        raise RuntimeError(
                            "UnifiedEventBus owner loop is not running; "
                            "refusing cross-loop publication"
                        )
                    concurrent_future = asyncio.run_coroutine_threadsafe(
                        publish(event_name, payload), bus_loop
                    )
                    await asyncio.wrap_future(concurrent_future)
                else:
                    result = publish(event_name, payload)
                    if asyncio.iscoroutine(result):
                        await result
            elif hasattr(self._event_bus, "publish_event"):
                self._event_bus.publish_event(event_name, payload)
        except Exception as exc:
            logger.error("JobService event emission failed: %s", exc, exc_info=True)

    # ------------------------------------------------------------------
    # Client resolution
    # ------------------------------------------------------------------

    def _get_client(self):
        if self._client:
            return self._client
        try:
            from services.supabase import supabase_service
            return supabase_service.service_client or supabase_service.client
        except Exception:
            return None

    def _require_client(self):
        client = self._get_client()
        if client is None:
            raise DatabaseQueryError(
                message="Supabase client not available",
                context={"operation": "job_service"},
            )
        return client

    # ═══════════════════════════════════════════════════════════════════
    # Job Creation (ASYNC)
    # ═══════════════════════════════════════════════════════════════════

    async def create_scheduled_job(
        self, brand_id: str, workspace_id: str,
        slot_date: str, slot_hour: int, job_id: str,
        platform: str = "facebook",
        timezone_name: str = "UTC",
    ) -> AutomationJob:
        """Create a scheduled job for a specific time slot (async)."""
        if slot_hour < 0 or slot_hour > 23:
            raise ValueError(f"Invalid slot_hour: {slot_hour}")

        job = AutomationJob.for_scheduled_slot(
            brand_id=brand_id, workspace_id=workspace_id,
            slot_date=slot_date, slot_hour=slot_hour,
            job_id=job_id, platform=platform, timezone_name=timezone_name,
        )
        client = self._require_client()
        data = job.to_db_dict()
        try:
            loop = asyncio.get_event_loop()
            result = await loop.run_in_executor(
                None, lambda: client.table(self._table).insert(data).execute()
            )
            if result.data:
                saved = AutomationJob(**result.data[0])
                await self._emit("job.created", {
                    "job_id": saved.job_id, "brand_id": brand_id,
                    "workspace_id": saved.workspace_id,
                    "workflow_type": "scheduled", "platform": platform,
                })
                return saved
            raise DatabaseQueryError(message="Insert returned no data", context={"job_id": job_id})
        except Exception as e:
            error_str = str(e).lower()
            if "duplicate" in error_str or "unique" in error_str or "23505" in error_str:
                raise DuplicateJobError(
                    message=f"Slot already claimed: {job.idempotency_key}",
                    context={"idempotency_key": job.idempotency_key, "brand_id": brand_id},
                )
            raise DatabaseQueryError(message=f"Failed to create job: {job_id}", cause=e)

    async def create_scheduled_post_job(
        self,
        *,
        brand_id: str,
        workspace_id: str,
        source_record_id: str,
        slot_date: str,
        slot_hour: int,
        timezone_name: str,
        job_id: str,
        platform: str = "facebook",
    ) -> AutomationJob:
        """Create or reuse the single durable job for one scheduled_posts row."""
        from models.automation_job import AutomationJob

        candidate = AutomationJob.for_scheduled_post(
            brand_id=brand_id,
            workspace_id=workspace_id,
            source_record_id=source_record_id,
            slot_date=slot_date,
            slot_hour=slot_hour,
            timezone_name=timezone_name,
            job_id=job_id,
            platform=platform,
        )
        existing = await self.find_by_idempotency_key(
            candidate.idempotency_key,
            brand_id=brand_id,
            workspace_id=workspace_id,
        )
        if existing is not None:
            if (
                str(existing.brand_id) != str(brand_id)
                or str(existing.workspace_id) != str(workspace_id)
                or str(existing.source) != "scheduled"
            ):
                raise DuplicateJobError(
                    message="Scheduled-post job identity is already bound to another source",
                    context={"brand_id": brand_id, "workspace_id": workspace_id},
                )
            return existing

        client = self._require_client()
        try:
            loop = asyncio.get_running_loop()
            result = await loop.run_in_executor(
                None,
                lambda: client.table(self._table).insert(candidate.to_db_dict()).execute(),
            )
            if result.data:
                saved = AutomationJob(**result.data[0])
                await self._emit("job.created", {
                    "job_id": saved.job_id,
                    "brand_id": brand_id,
                    "workspace_id": workspace_id,
                    "workflow_type": "scheduled_post",
                    "platform": platform,
                })
                return saved
            raise DatabaseQueryError(
                message="Scheduled-post job insert returned no data",
                context={"job_id": job_id},
            )
        except Exception as exc:
            error_text = str(exc).lower()
            if "duplicate" in error_text or "unique" in error_text or "23505" in error_text:
                existing = await self.find_by_idempotency_key(
                    candidate.idempotency_key,
                    brand_id=brand_id,
                    workspace_id=workspace_id,
                )
                if existing is not None and str(existing.source) == "scheduled":
                    return existing
                raise DuplicateJobError(
                    message="Scheduled-post job idempotency identity conflict",
                    context={"brand_id": brand_id, "workspace_id": workspace_id},
                ) from exc
            if isinstance(exc, DatabaseQueryError):
                raise
            raise DatabaseQueryError(
                message="Failed to create scheduled-post automation job",
                context={"job_id": job_id},
                cause=exc,
            ) from exc

    async def create_manual_job(
        self,
        brand_id: str,
        workspace_id: str,
        job_id: str,
        platform: str = "facebook",
        *,
        topic: str | None = None,
        decision_id: str | None = None,
        caption: str | None = None,
        result: dict | None = None,
        status: "JobStatus | None" = None,
        idempotency_key: str | None = None,
    ) -> AutomationJob:
        """Create a manual trigger job (async).

        Optional topic/decision_id/caption are stored on the canonical
        AutomationJob shape (no obsolete payload/job_type fields).
        """
        from models.automation_job import JobStatus as _JS
        if idempotency_key:
            scoped_key = f"{brand_id}-manual-{idempotency_key}"
            existing = await self.find_by_idempotency_key(scoped_key)
            if existing:
                if str(existing.workspace_id) != str(workspace_id) or str(existing.brand_id) != str(brand_id):
                    raise DuplicateJobError(
                        message="Manual publish idempotency key belongs to a different scope",
                        context={"brand_id": brand_id, "workspace_id": workspace_id},
                    )
                return existing
        job = AutomationJob.for_manual_trigger(
            brand_id=brand_id, workspace_id=workspace_id, job_id=job_id,
            platform=platform, idempotency_key=idempotency_key,
        )
        if topic is not None:
            job.topic = topic
        if decision_id is not None:
            job.decision_id = decision_id
        extra = dict(result or {})
        if caption is not None:
            extra.setdefault("caption", caption)
        if extra:
            job.result = extra
        if status is not None:
            job.status = status
        else:
            job.status = _JS.QUEUED
        client = self._require_client()
        data = job.to_db_dict()
        try:
            loop = asyncio.get_event_loop()
            result = await loop.run_in_executor(
                None, lambda: client.table(self._table).insert(data).execute()
            )
            if result.data:
                saved = AutomationJob(**result.data[0])
                await self._emit("job.created", {
                    "job_id": saved.job_id, "brand_id": brand_id,
                    "workspace_id": saved.workspace_id,
                    "workflow_type": "manual", "platform": platform,
                })
                return saved
            raise DatabaseQueryError(message="Insert returned no data")
        except Exception as e:
            error_str = str(e).lower()
            if "duplicate" in error_str or "unique" in error_str or "23505" in error_str:
                if idempotency_key:
                    existing = await self.find_by_idempotency_key(job.idempotency_key)
                    if existing and str(existing.workspace_id) == str(workspace_id) and str(existing.brand_id) == str(brand_id):
                        return existing
                raise DuplicateJobError(
                    message=f"Manual job already exists: {job.idempotency_key}",
                    context={"idempotency_key": job.idempotency_key, "brand_id": brand_id},
                )
            raise DatabaseQueryError(message=f"Failed to create manual job: {job_id}", cause=e)

    # ═══════════════════════════════════════════════════════════════════
    # Job Retrieval (ASYNC)
    # ═══════════════════════════════════════════════════════════════════

    async def cancel_pending_job(
        self, job_id: str, workspace_id: str,
    ) -> Optional[AutomationJob]:
        """Atomically cancel a job only while it is still pending.

        The conditional status update is the concurrency boundary: a worker
        that has already claimed the job wins, and this method returns None.
        Running/publishing jobs are never reported as cancelled.
        """
        if not workspace_id:
            raise ValueError("workspace_id is required")
        client = self._require_client()
        now = datetime.now(timezone.utc).isoformat()
        pending_statuses = [
            JobStatus.CREATED.value,
            JobStatus.QUEUED.value,
            JobStatus.RETRY_PENDING.value,
        ]
        update_data = {
            "status": JobStatus.CANCELLED.value,
            "updated_at": now,
            "completed_at": now,
        }
        try:
            loop = asyncio.get_event_loop()
            result = await loop.run_in_executor(
                None,
                lambda: (
                    client.table(self._table)
                    .update(update_data)
                    .eq("job_id", job_id)
                    .eq("workspace_id", workspace_id)
                    .in_("status", pending_statuses)
                    .select("*")
                    .execute()
                ),
            )
            if not result.data:
                return None
            cancelled = AutomationJob(**result.data[0])
            await self._emit("job.status_changed", {
                "job_id": cancelled.job_id,
                "workspace_id": cancelled.workspace_id,
                "old_status": "PENDING",
                "new_status": JobStatus.CANCELLED.value,
                "brand_id": cancelled.brand_id,
            })
            return cancelled
        except Exception as exc:
            raise DatabaseQueryError(
                message=f"Failed to cancel pending job: {job_id}", cause=exc,
            )

    async def find_by_id(self, job_id: str) -> Optional[AutomationJob]:
        client = self._require_client()
        try:
            loop = asyncio.get_event_loop()
            result = await loop.run_in_executor(
                None, lambda: client.table(self._table).select("*").eq("job_id", job_id).execute()
            )
            return AutomationJob(**result.data[0]) if result.data else None
        except Exception as e:
            raise DatabaseQueryError(message=f"Failed to find job: {job_id}", cause=e)

    async def resolve_job_identity(
        self,
        identifier: str,
        *,
        workspace_id: str,
        brand_id: str | None = None,
    ) -> AutomationJobResolution:
        """Resolve one job by its primary key **or** its public ``job_id``.

        Durable publish handoffs record ``automation_jobs.id`` while workflow
        callers record ``automation_jobs.job_id``; both identify the same job.
        Resolution is always scoped to one workspace (and optionally one brand),
        and two different rows answering to the same identifier is reported as
        ambiguous rather than guessed: reconciliation must hold, not pick.
        """
        reference = str(identifier or "").strip()
        workspace = str(workspace_id or "").strip()
        brand = str(brand_id or "").strip()
        if not reference:
            raise ValueError("identifier is required")
        if len(reference) > 128:
            raise ValueError("identifier exceeds 128 characters")
        if not workspace:
            raise ValueError("workspace_id is required")

        client = self._require_client()
        loop = asyncio.get_running_loop()

        def _read(column: str):
            query = (
                client.table(self._table)
                .select("*")
                .eq(column, reference)
                .eq("workspace_id", workspace)
            )
            if brand:
                query = query.eq("brand_id", brand)
            return query.limit(2).execute()

        rows: dict[str, dict[str, Any]] = {}
        matched: set[str] = set()
        for column in JOB_IDENTITY_COLUMNS:
            try:
                result = await loop.run_in_executor(None, lambda c=column: _read(c))
            except Exception as exc:
                raise DatabaseQueryError(
                    message=f"Failed to resolve job identity: {reference}", cause=exc,
                )
            for row in getattr(result, "data", None) or []:
                if not isinstance(row, Mapping):
                    continue
                row = dict(row)
                if str(row.get("workspace_id") or "") != workspace:
                    continue
                if brand and str(row.get("brand_id") or "") != brand:
                    continue
                rows[str(row.get("id") or "")] = row
                matched.add(column)

        if not rows:
            return AutomationJobResolution(reason=JOB_IDENTITY_NOT_FOUND)
        if len(rows) > 1:
            logger.error(
                "Ambiguous automation job identity ws=%s brand=%s reference=%s candidates=%s",
                workspace, brand or "-", reference, sorted(rows),
            )
            return AutomationJobResolution(reason=JOB_IDENTITY_AMBIGUOUS)
        return AutomationJobResolution(
            job=AutomationJob(**next(iter(rows.values()))),
            reason=JOB_IDENTITY_RESOLVED,
            matched_columns=tuple(sorted(matched)),
        )

    async def find_archived_by_job_id(
        self, job_id: str, *, brand_id: str, workspace_id: str
    ) -> Optional[dict]:
        """Return an archived terminal job only inside its owning tenant scope."""
        if not job_id or not str(job_id).strip():
            raise ValueError("job_id is required")
        if not brand_id or not str(brand_id).strip():
            raise ValueError("brand_id is required")
        if not workspace_id or not str(workspace_id).strip():
            raise ValueError("workspace_id is required")
        client = self._require_client()
        try:
            loop = asyncio.get_running_loop()
            result = await loop.run_in_executor(
                None,
                lambda: client.table("automation_job_recovery_archive")
                .select(
                    "job_id,idempotency_key,workspace_id,brand_id,attempt_count,"
                    "max_attempts,last_error_code,last_error,archive_reason,archived_at"
                )
                .eq("job_id", job_id)
                .eq("brand_id", brand_id)
                .eq("workspace_id", workspace_id)
                .limit(1)
                .execute(),
            )
            return dict(result.data[0]) if result.data else None
        except Exception as exc:
            raise DatabaseQueryError(
                message="Failed to check archived automation job id",
                context={"job_id": job_id, "brand_id": brand_id, "workspace_id": workspace_id},
                cause=exc,
            )

    async def find_archived_by_idempotency_key(
        self, idempotency_key: str, *, brand_id: str, workspace_id: str
    ) -> Optional[dict]:
        """Return the immutable terminal archive row for a scheduled slot.

        The failed-job sweep removes live rows after the retry limit but keeps
        the idempotency key in automation_job_recovery_archive. Callers must
        consult this record before creating a job for that same slot again.
        """
        if not idempotency_key or not str(idempotency_key).strip():
            raise ValueError("idempotency_key is required")
        if not brand_id or not str(brand_id).strip():
            raise ValueError("brand_id is required")
        if not workspace_id or not str(workspace_id).strip():
            raise ValueError("workspace_id is required")
        client = self._require_client()
        try:
            loop = asyncio.get_running_loop()
            result = await loop.run_in_executor(
                None,
                lambda: client.table("automation_job_recovery_archive")
                .select(
                    "job_id,idempotency_key,workspace_id,brand_id,attempt_count,"
                    "max_attempts,last_error_code,last_error,archive_reason,archived_at"
                )
                .eq("idempotency_key", idempotency_key)
                .eq("brand_id", brand_id)
                .eq("workspace_id", workspace_id)
                .limit(1)
                .execute(),
            )
            return dict(result.data[0]) if result.data else None
        except Exception as exc:
            raise DatabaseQueryError(
                message="Failed to check archived automation job idempotency",
                context={"idempotency_key": idempotency_key, "brand_id": brand_id, "workspace_id": workspace_id},
                cause=exc,
            )

    async def find_by_idempotency_key(
        self,
        idempotency_key: str,
        *,
        brand_id: str | None = None,
        workspace_id: str | None = None,
    ) -> Optional[AutomationJob]:
        """Find one job by its idempotency key, optionally bound to its tenant.

        Tenant filters must be supplied together. Scheduler slot lookups should
        always supply both so a colliding key cannot return another workspace's
        automation job.
        """
        if (brand_id is None) != (workspace_id is None):
            raise ValueError("brand_id and workspace_id must be supplied together")
        client = self._require_client()
        try:
            def _query():
                query = (
                    client.table(self._table)
                    .select("*")
                    .eq("idempotency_key", idempotency_key)
                )
                if brand_id is not None and workspace_id is not None:
                    query = query.eq("brand_id", brand_id).eq("workspace_id", workspace_id)
                return query.limit(1).execute()

            loop = asyncio.get_running_loop()
            result = await loop.run_in_executor(None, _query)
            return AutomationJob(**result.data[0]) if result.data else None
        except Exception as e:
            logger.error("Failed to find job by idempotency key: %s", e)
            return None

    async def has_recent_provider_outage(
        self,
        brand_id: str,
        workspace_id: str,
        cooldown_seconds: int = 1800,
    ) -> bool:
        """Return whether this exact tenant brand has a recent provider outage.

        Only the dedicated AI_PROVIDER_UNAVAILABLE failure code opens this
        cooldown. Database errors propagate so callers can fail closed.
        """
        if not brand_id or not workspace_id:
            raise ValueError("brand_id and workspace_id are required")
        client = self._require_client()
        try:
            loop = asyncio.get_event_loop()
            result = await loop.run_in_executor(
                None,
                lambda: (
                    client.table(self._table)
                    .select("created_at,last_error_code")
                    .eq("brand_id", brand_id)
                    .eq("workspace_id", workspace_id)
                    .eq("status", JobStatus.FAILED.value)
                    .eq("last_error_code", "AI_PROVIDER_UNAVAILABLE")
                    .order("created_at", desc=True)
                    .limit(1)
                    .execute()
                ),
            )
            rows = result.data or []
            if not rows:
                return False
            raw_created = rows[0].get("created_at")
            if not raw_created:
                return True
            created = datetime.fromisoformat(str(raw_created).replace("Z", "+00:00"))
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            age_seconds = (datetime.now(timezone.utc) - created.astimezone(timezone.utc)).total_seconds()
            return age_seconds < max(0, int(cooldown_seconds))
        except Exception as exc:
            raise DatabaseQueryError(
                message=f"Failed to inspect provider cooldown for brand: {brand_id}",
                cause=exc,
            )

    async def find_by_brand(
        self,
        brand_id: str,
        status: Optional[JobStatus] = None,
        limit: int = 50,
        *,
        oldest_first: bool = False,
        workflow_type: Optional[WorkflowType] = None,
        source: Optional[str] = None,
        workspace_id: str | None = None,
    ) -> List[AutomationJob]:
        """Find brand jobs, optionally constrained to one workspace."""
        if workspace_id is not None and not str(workspace_id).strip():
            raise ValueError("workspace_id must be a concrete value when supplied")
        client = self._require_client()
        try:
            loop = asyncio.get_event_loop()
            query = client.table(self._table).select("*").eq("brand_id", brand_id)
            if workspace_id is not None:
                query = query.eq("workspace_id", workspace_id)
            if status:
                query = query.eq("status", status.value)
            if workflow_type:
                query = query.eq("workflow_type", workflow_type.value)
            if source:
                query = query.eq("source", source)
            result = await loop.run_in_executor(
                None,
                lambda: query.order(
                    "created_at", desc=not oldest_first
                ).limit(limit).execute(),
            )
            return [AutomationJob(**row) for row in (result.data or [])]
        except Exception as e:
            raise DatabaseQueryError(message=f"Failed to find jobs for brand: {brand_id}", cause=e)

    async def find_by_workspace(
        self,
        workspace_id: str,
        limit: int = 100,
    ) -> List[AutomationJob]:
        """Read recent automation jobs for exactly one authenticated workspace.

        This read model is intentionally workspace-only: callers cannot omit
        the tenant key or request a platform-wide collection. The limit is
        bounded to keep Director publishing evidence queries predictable.
        """
        scope = str(workspace_id or "").strip()
        if not scope:
            raise ValueError("workspace_id is required")
        bounded_limit = max(1, min(200, int(limit)))
        client = self._require_client()
        try:
            loop = asyncio.get_event_loop()
            result = await loop.run_in_executor(
                None,
                lambda: (
                    client.table(self._table)
                    .select("*")
                    .eq("workspace_id", scope)
                    .order("created_at", desc=True)
                    .limit(bounded_limit)
                    .execute()
                ),
            )
            return [AutomationJob(**row) for row in (result.data or [])]
        except Exception as exc:
            raise DatabaseQueryError(
                message="Failed to read automation jobs for the authenticated workspace",
                cause=exc,
            )

    async def is_slot_claimed(
        self, idempotency_key: str, *, workspace_id: str | None = None,
    ) -> bool:
        if workspace_id is not None and not str(workspace_id).strip():
            raise ValueError("workspace_id must be a concrete value when supplied")
        client = self._require_client()
        try:
            loop = asyncio.get_event_loop()

            def _query():
                query = client.table(self._table).select("id").eq("idempotency_key", idempotency_key)
                if workspace_id is not None:
                    query = query.eq("workspace_id", workspace_id)
                return query.limit(1).execute()

            result = await loop.run_in_executor(None, _query)
            return bool(result.data)
        except Exception as e:
            logger.error("Database unavailable — failing closed: %s", e)
            return True

    # ═══════════════════════════════════════════════════════════════════
    # State Transitions (ASYNC)
    # ═══════════════════════════════════════════════════════════════════

    async def transition(self, job: AutomationJob, new_status: JobStatus) -> AutomationJob:
        old_status = job.status
        if not job.transition_to(new_status):
            raise ValueError(f"Invalid state transition: {old_status.value} → {new_status.value}")
        client = self._require_client()
        try:
            update_data = {
                "status": job.status.value,
                "updated_at": job.updated_at.isoformat(),
            }
            # mark_published sets these fields before the PUBLISHED transition.
            # Persist them with the state change so the durable job row carries
            # the provider receipt and result, not only the terminal status.
            if job.platform_post_id is not None:
                update_data["platform_post_id"] = job.platform_post_id
            if job.result is not None:
                update_data["result"] = job.result
            if job.started_at:
                update_data["started_at"] = job.started_at.isoformat()
            if job.completed_at:
                update_data["completed_at"] = job.completed_at.isoformat()
            if job.duration_ms is not None:
                update_data["duration_ms"] = job.duration_ms
            # State transitions must persist receipt metadata set before the
            # transition, especially PUBLISHING -> PUBLISHED.
            if getattr(job, "social_account_id", None):
                update_data["social_account_id"] = job.social_account_id
            if getattr(job, "platform_post_id", None):
                update_data["platform_post_id"] = job.platform_post_id
            if getattr(job, "result", None) is not None:
                update_data["result"] = job.result

            loop = asyncio.get_event_loop()
            result = await loop.run_in_executor(
                None,
                lambda: (
                    client.table(self._table)
                    .update(update_data)
                    .eq("id", job.id)
                    .eq("brand_id", job.brand_id)
                    .eq("workspace_id", job.workspace_id)
                    .eq("status", old_status.value)
                    .select("*")
                    .execute()
                ),
            )
            if result.data:
                updated = AutomationJob(**result.data[0])
                await self._emit("job.status_changed", {
                    "job_id": updated.job_id,
                    "workspace_id": updated.workspace_id,
                    "old_status": old_status.value,
                    "new_status": new_status.value,
                    "brand_id": updated.brand_id,
                })
                return updated
            raise DatabaseQueryError(message=f"Update returned no data for job {job.id}")
        except ValueError:
            raise
        except Exception as e:
            # Keep the caller-facing error bounded while preserving enough
            # sanitized database diagnostics to distinguish a row-filter miss,
            # RLS/permission failure, PostgREST error, or missing representation.
            cause = getattr(e, "cause", None) or e
            logger.error(
                "Automation job transition persistence failed job=%s diagnostics=%s",
                job.job_id,
                _bounded_error_fields(cause),
            )
            raise DatabaseQueryError(message=f"Failed to transition job {job.job_id}", cause=e)

    # ═══════════════════════════════════════════════════════════════════
    # Recovery (ASYNC — uses asyncio.Lock)
    # ═══════════════════════════════════════════════════════════════════

    async def archive_abandoned_unstarted_job(
        self,
        *,
        job_id: str,
        brand_id: str,
        workspace_id: str,
        idempotency_key: str,
        expected_status: JobStatus = JobStatus.CREATED,
        stale_minutes: int = 15,
    ) -> Optional[dict[str, Any]]:
        """Archive an abandoned CREATED/QUEUED job; never execute it.

        No persisted step checkpoint exists that lets the workflow engine skip
        completed steps (``workflows/base.py`` always runs every step from the
        start), so requeueing an unstarted job would replay the pipeline from
        scratch. This method therefore never moves a row to QUEUED/RUNNING.
        It applies only the established recovery-archive policy: keep an
        immutable snapshot in ``automation_job_recovery_archive`` and remove
        the live row, and only when the job provably never started and no
        durable dispatch evidence exists. Any evidence, lookup error, or CAS
        loss holds the row.
        """
        job_id = str(job_id or "").strip()
        brand_id = str(brand_id or "").strip()
        workspace_id = str(workspace_id or "").strip()
        idempotency_key = str(idempotency_key or "").strip()
        if not all((job_id, brand_id, workspace_id, idempotency_key)):
            return None
        try:
            expected = JobStatus(expected_status)
        except ValueError:
            return None
        if expected not in {JobStatus.CREATED, JobStatus.QUEUED}:
            return None

        client = self._require_client()
        surface = "automation_jobs_read"
        try:
            loop = asyncio.get_running_loop()
            try:
                result = await loop.run_in_executor(
                    None,
                    lambda: (
                        client.table(self._table).select("*")
                        .eq("job_id", job_id).eq("brand_id", brand_id)
                        .eq("workspace_id", workspace_id)
                        .eq("idempotency_key", idempotency_key)
                        .limit(1).execute()
                    ),
                )
            except Exception as exc:
                raise _RecoveryEvidenceError(surface, exc) from exc
            rows = getattr(result, "data", None) or []
            if len(rows) != 1:
                return None
            row = dict(rows[0])
            if (
                str(row.get("status") or "").upper() != expected.value
                or str(row.get("source") or "").lower() != "scheduled"
                or str(row.get("workflow_type") or "") != WorkflowType.CONTENT_PUBLISH.value
                or int(row.get("attempt_count") or 0) != 0
                or row.get("started_at") is not None
                or row.get("completed_at") is not None
                or row.get("decision_id") is not None
                or row.get("platform_post_id") is not None
                or row.get("result") is not None
                or row.get("last_error_code") is not None
            ):
                return None
            row_id = str(row.get("id") or "").strip()
            updated_at = row.get("updated_at")
            if not row_id or not updated_at:
                return None
            updated = datetime.fromisoformat(str(updated_at).replace("Z", "+00:00"))
            if updated.tzinfo is None:
                updated = updated.replace(tzinfo=timezone.utc)
            age_seconds = (datetime.now(timezone.utc) - updated.astimezone(timezone.utc)).total_seconds()
            if age_seconds < max(1, int(stale_minutes)) * 60:
                return None

            async def evidence_rows(
                table: str, filters: dict[str, str], columns: str = "id",
            ) -> list[dict[str, Any]]:
                """Read one bounded evidence surface or fail closed.

                A lookup error is never treated as "no evidence": it raises so
                the caller holds the job for reconciliation.
                """
                def _query():
                    query = client.table(table).select(columns)
                    for key, value in filters.items():
                        query = query.eq(key, value)
                    return query.limit(1).execute()
                try:
                    check = await loop.run_in_executor(None, _query)
                except Exception as exc:
                    raise _RecoveryEvidenceError(table, exc) from exc
                return list(getattr(check, "data", None) or [])

            # A missing record is meaningful only after both durable hand-off
            # surfaces were successfully queried. Query failures hold.
            if await evidence_rows("publish_outbox", {
                "workspace_id": workspace_id, "brand_id": brand_id,
                "automation_job_id": job_id,
            }):
                return None
            if await evidence_rows("publish_outbox", {
                "workspace_id": workspace_id, "brand_id": brand_id,
                "idempotency_key": idempotency_key,
            }):
                return None
            if await evidence_rows("action_outbox", {
                "workspace_id": workspace_id, "action_type": "publish_content",
                "parameters->>automation_job_id": job_id,
            }, columns="intent_id"):
                return None
            if await evidence_rows("action_outbox", {
                "workspace_id": workspace_id, "idempotency_key": idempotency_key,
            }, columns="intent_id"):
                return None

            # external_execution_ledger.workspace_id is not guaranteed to share
            # the platform's text workspace identifier: the deployed column may
            # be UUID-typed, and ExecutionLedger.begin stores the UUID-v5 form
            # of the workspace string. Filtering it with the raw workspace id
            # makes PostgREST reject the whole request (22P02). The idempotency
            # key is the durable dispatch identity, so query it alone and bind
            # the tenant client-side.
            ledger_rows = await evidence_rows("external_execution_ledger", {
                "idempotency_key": idempotency_key,
            }, columns="execution_id,workspace_id,idempotency_key")
            if ledger_rows:
                try:
                    from services.execution_ledger import _workspace_uuid
                    ledger_workspace = _workspace_uuid(workspace_id)
                except Exception:
                    ledger_workspace = None
                bindings = {str(item.get("workspace_id") or "") for item in ledger_rows}
                # Any row for this key is dispatch evidence. A row bound to a
                # different tenant is ambiguous, so it also holds (fail-closed).
                logger.info(
                    "Abandoned job ledger evidence: job=%s rows=%d "
                    "workspace_binding_matched=%s",
                    job_id, len(ledger_rows),
                    workspace_id in bindings or ledger_workspace in bindings,
                )
                return None

            archive_reason = f"abandoned_unstarted_{expected.value.lower()}"
            snapshot = dict(row)

            def _archive():
                return (
                    client.table("automation_job_recovery_archive")
                    .insert({
                        "job_id": job_id,
                        "idempotency_key": idempotency_key,
                        "workspace_id": workspace_id,
                        "brand_id": brand_id,
                        "attempt_count": 0,
                        "max_attempts": int(row.get("max_attempts") or 0),
                        "last_error_code": None,
                        "last_error": None,
                        "archived_job": snapshot,
                        "archive_reason": archive_reason,
                    })
                    .execute()
                )
            try:
                await loop.run_in_executor(None, _archive)
            except Exception as exc:
                # A duplicate row means an earlier attempt already recorded
                # this terminal identity; the delete CAS below still applies.
                if str(getattr(exc, "code", "")) != "23505":
                    raise _RecoveryEvidenceError(
                        "automation_job_recovery_archive", exc,
                    ) from exc

            def _delete():
                return (
                    client.table(self._table).delete()
                    .eq("id", row_id).eq("job_id", job_id)
                    .eq("brand_id", brand_id).eq("workspace_id", workspace_id)
                    .eq("idempotency_key", idempotency_key)
                    .eq("status", expected.value)
                    .eq("attempt_count", 0).eq("updated_at", updated_at)
                    .is_("started_at", "null").is_("completed_at", "null")
                    .is_("decision_id", "null").is_("platform_post_id", "null")
                    .is_("result", "null").is_("last_error_code", "null")
                    .select("id").execute()
                )
            try:
                deleted = await loop.run_in_executor(None, _delete)
            except Exception as exc:
                raise _RecoveryEvidenceError("automation_jobs_delete", exc) from exc
            if len(getattr(deleted, "data", None) or []) != 1:
                logger.warning(
                    "Abandoned job archive held: job=%s status=%s "
                    "row changed before delete",
                    job_id, expected.value,
                )
                return None
            logger.warning(
                "Abandoned unstarted job archived: job=%s status=%s reason=%s",
                job_id, expected.value, archive_reason,
            )
            return {
                "job_id": job_id,
                "status": expected.value,
                "archive_reason": archive_reason,
                "archived": True,
            }
        except Exception as exc:
            failed_surface = (
                exc.surface if isinstance(exc, _RecoveryEvidenceError)
                else "automation_jobs_archive"
            )
            cause = exc.cause if isinstance(exc, _RecoveryEvidenceError) else exc
            fields = _bounded_error_fields(cause)
            logger.warning(
                "Evidence-gated abandoned job archive held: job=%s brand=%s "
                "workspace=%s surface=%s error=%s code=%s message=%s "
                "details_present=%s details_length=%s hint=%s",
                job_id, brand_id, workspace_id, failed_surface,
                fields["error_class"], fields["error_code"],
                fields["error_message"], fields["error_details_present"],
                fields["error_details_length"], fields["error_hint"],
            )
            return None

    async def recover_safe_pre_publish_stale_job(
        self,
        *,
        job_id: str,
        brand_id: str,
        workspace_id: str,
        idempotency_key: str,
    ) -> Optional[AutomationJob]:
        """CAS-requeue one scheduled job only with complete single-attempt pre-publish proof.

        Generic STALE jobs are never replayed. This narrow path requires a
        single recorded attempt that completed topic selection and failed only
        during transient Scripture context retrieval, before generation or
        publication. Ambiguous history, provider receipts, outbox rows, scope
        mismatches, exhausted budgets, or CAS races are held for reconciliation.
        """
        job_id = str(job_id or "").strip()
        brand_id = str(brand_id or "").strip()
        workspace_id = str(workspace_id or "").strip()
        idempotency_key = str(idempotency_key or "").strip()
        if not all((job_id, brand_id, workspace_id, idempotency_key)):
            raise ValueError("job_id, brand_id, workspace_id and idempotency_key are required")

        client = self._require_client()
        loop = asyncio.get_running_loop()
        try:
            result = await loop.run_in_executor(
                None,
                lambda: (
                    client.table(self._table)
                    .select("*")
                    .eq("job_id", job_id)
                    .eq("brand_id", brand_id)
                    .eq("workspace_id", workspace_id)
                    .eq("idempotency_key", idempotency_key)
                    .limit(1)
                    .execute()
                ),
            )
            rows = getattr(result, "data", None) or []
            if len(rows) != 1:
                return None
            row = dict(rows[0])

            # Do not infer safety from a stale timeout or a partial latest result.
            # This specific proof is valid only when there has been exactly one
            # attempt and that complete attempt failed before content generation.
            if (
                str(row.get("status") or "").upper() != JobStatus.STALE.value
                or str(row.get("source") or "").lower() != "scheduled"
                or str(row.get("workflow_type") or "") != WorkflowType.CONTENT_PUBLISH.value
                or row.get("completed_at") is not None
                or str(row.get("last_error_code") or "") != "WORKFLOW_FAILED"
                or int(row.get("attempt_count") or 0) != 1
                or int(row.get("max_attempts") or 0) <= 1
                or int(row.get("attempt_count") or 0) >= int(row.get("max_attempts") or 0)
                or str(row.get("platform_post_id") or "").strip()
            ):
                return None

            evidence = row.get("result")
            if (
                not isinstance(evidence, dict)
                or set(evidence) - {
                    "duration_ms", "failed_steps", "workflow_name",
                    "schema_version", "completed_steps",
                }
                or evidence.get("workflow_name") != "post_publish"
                or evidence.get("schema_version") != 1
            ):
                return None
            completed = evidence.get("completed_steps")
            failed = evidence.get("failed_steps")
            if completed != ["select_topic"] or not isinstance(failed, list) or len(failed) != 1:
                return None
            failure = failed[0]
            if not isinstance(failure, dict):
                return None
            if (
                set(failure) - {"step", "error", "detail", "error_code", "latency_ms"}
                or str(failure.get("step") or "") != "knowledge_context"
                or str(failure.get("error_code") or "") != "knowledge_context_transient_failure"
                or not isinstance(failure.get("detail"), dict)
                or set(failure["detail"]) != {"brand_id"}
                or str(failure["detail"].get("brand_id") or "") != brand_id
            ):
                return None

            # Refuse any positive publication evidence anywhere in the result,
            # even if a malformed producer also supplied apparently safe steps.
            forbidden_keys = {
                "platform_post_id", "provider_object_id", "post_id",
                "provider_receipt", "publish_receipt", "outbox_id",
            }

            def contains_receipt(value: Any) -> bool:
                if isinstance(value, dict):
                    return any(
                        str(key).lower() in forbidden_keys or contains_receipt(item)
                        for key, item in value.items()
                    )
                if isinstance(value, list):
                    return any(contains_receipt(item) for item in value)
                return False

            if contains_receipt(evidence):
                return None

            # Check both durable outbox identities. Any row or query error
            # blocks recovery; a missing outbox record alone is not proof, but
            # a present one is evidence that publication may have been handed off.
            async def outbox_exists(column: str, value: str) -> bool:
                query_result = await loop.run_in_executor(
                    None,
                    lambda: (
                        client.table("publish_outbox")
                        .select("id")
                        .eq("workspace_id", workspace_id)
                        .eq("brand_id", brand_id)
                        .eq(column, value)
                        .limit(1)
                        .execute()
                    ),
                )
                return bool(getattr(query_result, "data", None))

            # Outbox rows may carry either durable job identity (the primary
            # key or the public job_id), so a handoff bound to the other one
            # must still block recovery.
            row_id = str(row.get("id") or "").strip()
            if await outbox_exists("automation_job_id", job_id):
                return None
            if row_id and row_id != job_id and await outbox_exists("automation_job_id", row_id):
                return None
            if await outbox_exists("idempotency_key", idempotency_key):
                return None

            updated_at = row.get("updated_at")
            if not row_id or not updated_at:
                return None

            # First CAS: STALE -> RETRY_PENDING. Tenant, job identity, slot,
            # attempt count, update timestamp, last error, and receipt absence
            # must all still match the row we inspected.
            retry_result = await loop.run_in_executor(
                None,
                lambda: (
                    client.table(self._table)
                    .update({"status": JobStatus.RETRY_PENDING.value})
                    .eq("id", row_id)
                    .eq("job_id", job_id)
                    .eq("brand_id", brand_id)
                    .eq("workspace_id", workspace_id)
                    .eq("idempotency_key", idempotency_key)
                    .eq("status", JobStatus.STALE.value)
                    .eq("attempt_count", 1)
                    .eq("updated_at", updated_at)
                    .eq("last_error_code", "WORKFLOW_FAILED")
                    .is_("platform_post_id", "null")
                    .select("*")
                    .execute()
                ),
            )
            retry_rows = getattr(retry_result, "data", None) or []
            if len(retry_rows) != 1:
                return None

            retry_row = dict(retry_rows[0])
            retry_updated_at = retry_row.get("updated_at")
            if not retry_updated_at:
                return None

            # Second CAS: RETRY_PENDING -> QUEUED. Keep the original job and
            # idempotency key; a lost race remains visible for reconciliation.
            queued_result = await loop.run_in_executor(
                None,
                lambda: (
                    client.table(self._table)
                    .update({"status": JobStatus.QUEUED.value})
                    .eq("id", row_id)
                    .eq("job_id", job_id)
                    .eq("brand_id", brand_id)
                    .eq("workspace_id", workspace_id)
                    .eq("idempotency_key", idempotency_key)
                    .eq("status", JobStatus.RETRY_PENDING.value)
                    .eq("attempt_count", 1)
                    .eq("updated_at", retry_updated_at)
                    .is_("platform_post_id", "null")
                    .select("*")
                    .execute()
                ),
            )
            queued_rows = getattr(queued_result, "data", None) or []
            if len(queued_rows) != 1:
                return None
            queued = AutomationJob(**dict(queued_rows[0]))
            await self._emit("job.recovered_pre_publish", {
                "job_id": queued.job_id,
                "brand_id": queued.brand_id,
                "workspace_id": queued.workspace_id,
                "idempotency_key": queued.idempotency_key,
                "recovery_basis": "single_attempt_knowledge_context_transient_failure",
            })
            return queued
        except Exception as exc:
            logger.warning(
                "Evidence-gated stale job recovery held for reconciliation: job=%s brand=%s workspace=%s error=%s",
                job_id, brand_id, workspace_id, exc,
            )
            return None

    async def recover_stale_jobs(self, stale_minutes: int = 15) -> int:
        """Recover stale jobs with async lock."""
        async with self._recovery_lock:
            if "global" in self._recovery_in_progress:
                return 0
            self._recovery_in_progress.add("global")
            try:
                stale_jobs = await self.detect_stale_jobs(stale_minutes)
                recovered = 0
                for job in stale_jobs:
                    try:
                        await self.transition(job, JobStatus.STALE)
                        recovered += 1
                    except Exception:
                        pass
                return recovered
            finally:
                self._recovery_in_progress.discard("global")

    async def detect_stale_jobs(self, stale_minutes: int = 15) -> List[AutomationJob]:
        client = self._require_client()
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=stale_minutes)).isoformat()
        try:
            loop = asyncio.get_event_loop()
            result = await loop.run_in_executor(
                None,
                lambda: client.table(self._table)
                .select("*")
                .in_("status", ["RUNNING", "GENERATING", "RENDERING", "PUBLISHING"])
                .lt("updated_at", cutoff)
                .execute(),
            )
            return [AutomationJob(**row) for row in (result.data or [])]
        except Exception as e:
            logger.error("Fallback stale detection failed: %s", e)
            return []

    # ═══════════════════════════════════════════════════════════════════
    # Health (v5.0.1 FIX: unknown instead of degraded)
    # ═══════════════════════════════════════════════════════════════════

    def health_check(self) -> dict:
        try:
            from services.job_stats_service import get_job_stats_service
            stats_service = get_job_stats_service()
            result = stats_service.health_check()
            # v5.0.1: Propagate unknown/not_configured so MetaEngine investigates
            if result.get("status") in ("not_configured", "unknown"):
                result["status"] = "unknown"
            from core.director_signal_contract import director_signal_metrics
            result = dict(result)
            metrics = dict(result.get("metrics") or {}) if isinstance(result.get("metrics"), dict) else {}
            signals = self._director_backlog_signals(result)
            metrics.update(director_signal_metrics(signals))
            result["metrics"] = metrics
            return result
        except Exception as e:
            logger.error("JobService health check failed: %s", e)
            from core.director_signal_contract import director_signal_metrics
            return {"status": "unknown", "error": str(e)[:200], "metrics": director_signal_metrics()}

    @staticmethod
    def _director_backlog_signals(health_result: dict) -> list[dict]:
        """Publish a conservative advisory only from explicit, healthy stats.

        The Director's capability/sector and governance checks remain authoritative.
        Degraded, unhealthy, unknown, missing, or malformed evidence produces no signal.
        """
        if not isinstance(health_result, dict):
            return []
        status = str(health_result.get("status", "unknown")).strip().lower()
        if status not in {"healthy", "nominal", "ok", "ready"}:
            return []
        stats = health_result.get("stats")
        if not isinstance(stats, dict):
            return []
        status_counts = stats.get("status_counts")
        if not isinstance(status_counts, dict):
            return []

        def _count(key: str) -> int | None:
            value = status_counts.get(key, 0)
            if isinstance(value, bool):
                return None
            try:
                parsed = int(value)
            except (TypeError, ValueError, OverflowError):
                return None
            if parsed < 0 or str(parsed) != str(value).strip():
                # Permit ordinary integer values, but not lossy floats or malformed text.
                if not isinstance(value, int) or parsed < 0:
                    return None
            return parsed

        failed = _count("FAILED")
        stale = _count("STALE")
        if failed is None or stale is None or failed + stale <= 0:
            return []
        return [{
            "capability": "optimize_infrastructure",
            "description": f"Review job backlog: {failed} failed and {stale} stale jobs remain below the service alert threshold",
            "params": {"component": "job_service"},
            "confidence": 0.72,
            "impact_score": min(60, 20 + failed * 2 + stale * 3),
            "mission_priority": 45,
            "rationale": f"JobStatsService reported healthy status with explicit status_counts: FAILED={failed}, STALE={stale}. This is an advisory review, not an automatic retry or job mutation.",
        }]

    def get_status(self) -> dict:
        return self.health_check()

    async def reset_to_pending(self, job_id: str) -> Optional[AutomationJob]:
        job = await self.find_by_id(job_id)
        if not job:
            return None
        if job.status == JobStatus.RETRY_PENDING:
            return await self.transition(job, JobStatus.QUEUED)
        return job

    async def mark_published(
        self,
        job: AutomationJob,
        *,
        post_id: Optional[str] = None,
        social_account_id: Optional[str] = None,
        result: Optional[dict] = None,
        outbox_receipt: Optional[Mapping[str, Any]] = None,
    ) -> AutomationJob:
        """Persist PUBLISHED together with its confirmed provider receipt."""
        post_id = str(post_id or "").strip()
        if not post_id:
            raise ValueError(
                "Cannot mark job PUBLISHED without a confirmed provider post ID"
            )
        current = job
        if current.status == JobStatus.QUEUED:
            current = await self.transition(current, JobStatus.RUNNING)
        if current.status == JobStatus.DELEGATED:
            return await self._mark_delegated_published(
                current,
                post_id=post_id,
                social_account_id=social_account_id,
                result=result,
                outbox_receipt=outbox_receipt,
            )
        if current.status in {JobStatus.RUNNING, JobStatus.GENERATING, JobStatus.VALIDATING, JobStatus.RENDERING, JobStatus.READY}:
            current = await self.transition(current, JobStatus.PUBLISHING)
        if current.status == JobStatus.PUBLISHING:
            current.platform_post_id = post_id
            if social_account_id:
                current.social_account_id = str(social_account_id)
            if result is not None:
                current.result = result
            return await self.transition(current, JobStatus.PUBLISHED)
        if current.status == JobStatus.PUBLISHED:
            existing_post_id = str(getattr(current, "platform_post_id", None) or "").strip()
            if existing_post_id and existing_post_id != post_id:
                raise ValueError(
                    f"Conflicting provider receipt for published job {job.job_id}"
                )
            changed = False
            if not existing_post_id:
                current.platform_post_id = post_id
                changed = True
            if social_account_id and not getattr(current, "social_account_id", None):
                current.social_account_id = str(social_account_id)
                changed = True
            if result is not None and current.result != result:
                current.result = result
                changed = True
            # Repair legacy PUBLISHED rows whose transition persisted status
            # but dropped the provider receipt fields.
            return await self._persist_job(
                current, expected_status=JobStatus.PUBLISHED
            ) if changed else current
        raise ValueError(f"Cannot mark job {job.job_id} published from {current.status.value}")

    async def _mark_delegated_published(
        self,
        job: AutomationJob,
        *,
        post_id: str,
        social_account_id: Optional[str],
        result: Optional[dict],
        outbox_receipt: Optional[Mapping[str, Any]],
    ) -> AutomationJob:
        """Reconcile a DELEGATED job to PUBLISHED from a durable publish receipt.

        DELEGATED means the scheduler handed the slot to Director; only a
        confirmed external publication may close it. The receipt must return a
        real provider post ID, bind this workspace/brand/job identity, and
        re-read as ``published`` from the durable publish_outbox row. Mission
        admission or task completion alone is never evidence of publication,
        and nothing here publishes.
        """
        validate_publish_receipt(job, outbox_receipt, post_id=post_id)
        await self._attest_durable_publish_receipt(
            job, outbox_receipt, post_id=post_id,
        )
        job.platform_post_id = post_id
        if social_account_id:
            job.social_account_id = str(social_account_id)
        if result is not None:
            # Keep the recorded delegation: it is the evidence that ties this
            # slot to the mission whose publish just closed it.
            merged = dict(job.result) if isinstance(job.result, Mapping) else {}
            merged.update(result)
            job.result = merged
        return await self.transition(job, JobStatus.PUBLISHED)

    async def _attest_durable_publish_receipt(
        self,
        job: AutomationJob,
        receipt: Mapping[str, Any],
        *,
        post_id: str,
    ) -> None:
        """Re-read the receipt's publish_outbox row; the dict is not authority."""
        client = self._require_client()
        outbox_id = _receipt_text(receipt, "outbox_id")
        workspace_id = str(job.workspace_id or "").strip()

        def _read():
            return (
                client.table("publish_outbox")
                .select(
                    "id,workspace_id,brand_id,status,platform_post_id,"
                    "idempotency_key,automation_job_id,published_at,payload"
                )
                .eq("id", outbox_id)
                .eq("workspace_id", workspace_id)
                .limit(2)
                .execute()
            )

        try:
            response = await asyncio.get_running_loop().run_in_executor(None, _read)
        except Exception as exc:
            raise PublishReceiptError(
                "outbox_receipt_unreadable", f"{type(exc).__name__}"
            ) from exc
        rows = [
            dict(row) for row in (getattr(response, "data", None) or [])
            if isinstance(row, Mapping)
        ]
        if not rows:
            raise PublishReceiptError("outbox_receipt_missing")
        if len(rows) > 1:
            raise PublishReceiptError("outbox_receipt_ambiguous")
        row = rows[0]
        if str(row.get("workspace_id") or "") != workspace_id:
            raise PublishReceiptError("outbox_receipt_workspace_mismatch")
        if str(row.get("status") or "").strip() != "published":
            raise PublishReceiptError("outbox_receipt_not_published")
        durable_post_id = str(row.get("platform_post_id") or "").strip()
        if not durable_post_id:
            raise PublishReceiptError("outbox_receipt_post_id_missing")
        if durable_post_id != post_id:
            raise PublishReceiptError("outbox_receipt_post_id_mismatch")
        if str(row.get("brand_id") or "") != str(job.brand_id or ""):
            raise PublishReceiptError("outbox_receipt_brand_mismatch")
        if str(row.get("idempotency_key") or "") != _receipt_text(receipt, "idempotency_key"):
            raise PublishReceiptError("outbox_receipt_idempotency_mismatch")
        identities = {str(job.id or "").strip(), str(job.job_id or "").strip()} - {""}
        if str(row.get("automation_job_id") or "") not in identities:
            raise PublishReceiptError("outbox_receipt_job_identity_mismatch")
        self._assert_receipt_bound_to_job_handoff(job, row)

    @staticmethod
    def _assert_receipt_bound_to_job_handoff(
        job: AutomationJob, row: Mapping[str, Any]
    ) -> None:
        """Prove the durable outbox row is this job's mission handoff.

        ``automation_job_id`` alone is not enough: a stale or foreign published
        row can share the workspace and brand. The Director handoff payload
        carries the mission identity, and its correlation id is derived from the
        same scheduled request that the job recorded as its delegation. Only
        that chain may close the slot.
        """
        delegation = _validate_job_delegation(job)
        payload = row.get("payload")
        handoff = payload.get("director_handoff") if isinstance(payload, Mapping) else None
        if not isinstance(handoff, Mapping):
            raise PublishReceiptError(
                "outbox_receipt_handoff_missing",
                "durable row carries no Director handoff evidence",
            )
        action_parameters = handoff.get("action_parameters")
        if not isinstance(action_parameters, Mapping):
            raise PublishReceiptError("outbox_receipt_handoff_invalid")
        mission_id = str(handoff.get("mission_id") or "").strip()
        if not mission_id:
            raise PublishReceiptError("outbox_receipt_mission_missing")
        if str(action_parameters.get("workspace_id") or "").strip() != str(
            job.workspace_id or ""
        ).strip():
            raise PublishReceiptError("outbox_receipt_handoff_workspace_mismatch")
        if str(action_parameters.get("brand_id") or "").strip() != str(
            job.brand_id or ""
        ).strip():
            raise PublishReceiptError("outbox_receipt_handoff_brand_mismatch")
        if str(action_parameters.get("mission_id") or "").strip() != mission_id:
            raise PublishReceiptError("outbox_receipt_mission_mismatch")
        outbox_key = str(row.get("idempotency_key") or "").strip()
        if outbox_key != DIRECTOR_MISSION_PUBLISH_PREFIX + mission_id:
            raise PublishReceiptError(
                "outbox_receipt_mission_key_mismatch",
                "durable key is not the mission publish identity",
            )
        if str(action_parameters.get("idempotency_key") or "").strip() != outbox_key:
            raise PublishReceiptError("outbox_receipt_handoff_key_mismatch")
        delegation_correlation = str(delegation.get("correlation_id") or "").strip()
        if str(action_parameters.get("correlation_id") or "").strip() != delegation_correlation:
            raise PublishReceiptError(
                "outbox_receipt_correlation_mismatch",
                "handoff does not belong to this job's delegation",
            )

    async def reconcile_delegated_from_durable_outbox(
        self, job: AutomationJob
    ) -> DelegatedReconciliation:
        """Close one DELEGATED job from an already-published durable outbox row.

        This is the crash-window recovery path: the provider published and the
        outbox row is durably ``published``, but the job write never happened.
        It is deliberately per-job and read-mostly: it never claims, publishes,
        replays, or bulk-updates. A row is only used when it is the single
        published outbox row for this exact job identity and it passes the same
        mission/handoff binding as the live reconciler. Anything ambiguous or
        unprovable is left untouched for an operator.
        """
        if job is None or job.status != JobStatus.DELEGATED:
            return DelegatedReconciliation(job=job, reason=DELEGATED_NOT_DELEGATED)
        workspace_id = str(job.workspace_id or "").strip()
        brand_id = str(job.brand_id or "").strip()
        identities = [
            value for value in (str(job.id or "").strip(), str(job.job_id or "").strip())
            if value
        ]
        if not workspace_id or not brand_id or not identities:
            return DelegatedReconciliation(job=job, reason=DELEGATED_MISSING_SCOPE)

        client = self._require_client()
        loop = asyncio.get_running_loop()

        def _read(identity: str):
            return (
                client.table("publish_outbox")
                .select(
                    "id,workspace_id,brand_id,status,platform_post_id,"
                    "idempotency_key,automation_job_id,published_at,payload"
                )
                .eq("automation_job_id", identity)
                .eq("workspace_id", workspace_id)
                .eq("brand_id", brand_id)
                .limit(5)
                .execute()
            )

        rows: dict[str, dict[str, Any]] = {}
        for identity in identities:
            try:
                response = await loop.run_in_executor(None, lambda value=identity: _read(value))
            except Exception as exc:
                raise PublishReceiptError(
                    "outbox_receipt_unreadable", type(exc).__name__
                ) from exc
            for row in getattr(response, "data", None) or []:
                if isinstance(row, Mapping):
                    rows[str(row.get("id") or "")] = dict(row)

        if not rows:
            return DelegatedReconciliation(job=job, reason=DELEGATED_NO_PUBLISHED_RECEIPT)

        active = [
            row for row in rows.values()
            if str(row.get("status") or "").strip() in {"pending", "processing", "uncertain"}
        ]
        if active:
            return DelegatedReconciliation(job=job, reason=DELEGATED_ACTIVE_OUTBOX)

        published = {
            row_id: row for row_id, row in rows.items()
            if str(row.get("status") or "").strip() == "published"
            and str(row.get("platform_post_id") or "").strip()
        }
        if not published:
            return DelegatedReconciliation(job=job, reason=DELEGATED_NO_PUBLISHED_RECEIPT)
        if len(published) > 1:
            return DelegatedReconciliation(job=job, reason=DELEGATED_AMBIGUOUS_RECEIPTS)

        row = next(iter(published.values()))
        post_id = str(row.get("platform_post_id") or "").strip()
        receipt = {
            "outbox_id": str(row.get("id") or ""),
            "status": str(row.get("status") or ""),
            "platform_post_id": post_id,
            "workspace_id": str(row.get("workspace_id") or ""),
            "brand_id": str(row.get("brand_id") or ""),
            "idempotency_key": str(row.get("idempotency_key") or ""),
            "automation_job_id": str(row.get("automation_job_id") or ""),
        }
        try:
            reconciled = await self.mark_published(
                job, post_id=post_id, outbox_receipt=receipt,
            )
        except PublishReceiptError as exc:
            return DelegatedReconciliation(
                job=job, reason=DELEGATED_RECEIPT_REJECTED, detail=exc.reason,
            )
        return DelegatedReconciliation(job=reconciled, reason=DELEGATED_RECONCILED)

    async def mark_failed(self, job: AutomationJob, *, error: str, error_code: Optional[str] = None, retryable: bool = False) -> AutomationJob:
        if job.status in TERMINAL_STATES and job.status != JobStatus.FAILED:
            raise ValueError(f"Cannot fail terminal job {job.job_id} from {job.status.value}")
        expected_status = job.status
        if not job.mark_failed(error=error, error_code=error_code, retryable=retryable):
            raise ValueError(f"Cannot fail job {job.job_id} from {job.status.value}")
        return await self._persist_job(job, expected_status=expected_status)

    async def hold_for_reconciliation(
        self,
        job: AutomationJob,
        *,
        error: str,
        error_code: str = "CHECKPOINT_HOLD",
    ) -> AutomationJob:
        """Park a job in STALE with an explicit hold code.

        This is deliberately not FAILED: the failed-job sweeper only selects
        FAILED rows, so a checkpoint hold cannot be automatically requeued and
        re-enter the workflow. The existing stale-recovery paths require
        different evidence (STALE_JOB / WORKFLOW_FAILED) and will not revive
        this row.
        """
        if job is None:
            return None
        if job.status in TERMINAL_STATES:
            return job

        expected_status = job.status
        job.last_error = str(error or "checkpoint hold")[:2000]
        job.last_error_code = str(error_code or "CHECKPOINT_HOLD")

        if job.status == JobStatus.STALE:
            return await self._persist_job(job, expected_status=JobStatus.STALE)

        if not job.transition_to(JobStatus.STALE):
            raise ValueError(
                f"Cannot hold job {job.job_id} from {job.status.value}"
            )
        return await self._persist_job(job, expected_status=expected_status)


    async def _persist_job(
        self,
        job: AutomationJob,
        *,
        expected_status: Optional[JobStatus] = None,
    ) -> AutomationJob:
        """Persist a job snapshot only while its observed lifecycle state still matches."""
        client = self._require_client()
        data = job.to_db_dict()

        def _update():
            query = (
                client.table(self._table)
                .update(data)
                .eq("id", job.id)
                .eq("brand_id", job.brand_id)
                .eq("workspace_id", job.workspace_id)
            )
            if expected_status is not None:
                query = query.eq("status", expected_status.value)
            return query.execute()

        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(None, _update)
        if result.data:
            return AutomationJob(**result.data[0])
        raise DatabaseQueryError(
            message=f"Job {job.job_id} changed state before persistence; refusing stale overwrite"
        )

    async def get_today_stats(self, brand_id: Optional[str] = None) -> dict:
        from services.job_stats_service import get_job_stats_service
        return get_job_stats_service().get_today_stats(brand_id=brand_id)

    async def recover_and_retry(self, stale_minutes: int = 15) -> int:
        return await self.recover_stale_jobs(stale_minutes=stale_minutes)



__all__ = ["JobService"]
