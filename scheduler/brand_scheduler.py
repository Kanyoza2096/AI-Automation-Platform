""""
Brand-aware scheduling engine — UNIFIED v4.0
Replaces PostScheduler with a multi-tenant BrandSchedulerManager.

v4.6 (2026-10-24) — SLOT TERMINAL SHORT-CIRCUIT IN DLQ RETRY:
  When a DLQ entry refers to a slot whose automation_job has already
  reached a terminal state (PUBLISHED or FAILED), the retry would run
  the workflow anyway and either re-publish a successful slot (duplicate
  post) or retry a permanently-failed slot (wasted work). The retry path
  now checks the slot's terminal status via _get_or_create_automation_job
  and acks the DLQ entry without executing the workflow. This replaces
  the previous "slot already claimed" branch that returned (None, None)
  and left the DLQ entry in place to retry forever.

v4.5 (2026-10-23) — DATE COERCION FIX IN DLQ RETRY:
  _retry_dead_letter_queue passed the DLQ's serialized `today` string
  directly to _trigger_workflow, which then called `.isoformat()` on it.
  Strings have no .isoformat(), so every DLQ retry failed at the same
  line, was re-pushed with the same stringified date, and re-failed on
  the next cycle — an infinite 60-second retry storm that flooded the
  scheduler log per brand. The fix coerces `today` back to a date and
  `hour` back to an int before the call. Coercion is idempotent: new
  entries (which still round-trip as strings through JSON) are handled
  by the same path.

v4.4 (2026-10-22) — REUSE QUEUED JOBS:
  _get_or_create_automation_job previously returned (None, None) for
  jobs whose status was QUEUED, so the pg_cron retry cascade (which
  moves STALE -> RETRY_PENDING -> QUEUED) silently abandoned the slot
  forever. This release reuses QUEUED jobs by returning them to the
  caller, which then transitions QUEUED -> RUNNING and retries the
  workflow.

v4.3 (2026-10-04) — ENUM STATUS COMPARISON FIX:
  _sync_brands read brand.status with str(...).lower() and compared
  against "active". BrandStatus is a str-subclass enum: str(BrandStatus
  .ACTIVE) returns 'BrandStatus.ACTIVE', not 'active'. The comparison
  therefore always failed and every brand was skipped on every boot.
  Fix: read .value for the primitive, matching _check_schedule's
  existing pattern.

v4.2 (2026-10-03) — ASYNC CONTEXT CORRECTNESS (preserved):
  - _recover_all_stale_jobs now awaits JobService methods directly.
  - _retry_dead_letter_queue extracts only accepted kwargs and reads
    retry_count from payload.
"""

import asyncio
import json
import os
import random
import time
import uuid
import logging
import threading
from datetime import datetime, timezone, date, timedelta
from typing import Dict, List, Optional, TYPE_CHECKING, Callable, Any
from collections import deque

from models.brand import Brand
from models.ai_profile import AIProfile
from models.automation_job import AutomationJob, JobStatus, WorkflowType
from repositories.brand_repository import BrandRepository
from repositories.ai_profile_repository import AIProfileRepository
from scheduler.brand_discovery import (
    WorkspaceBrandDiscoveryError,
    discover_workspace_brands,
    resolve_workspace_ids,
)
from services.content_routing import (
    ContentRouteDecision,
    concrete_workspace_id,
    content_publishing_enabled,
    content_publishing_route,
    director_content_routing_enabled,
    evaluate_brand_content_eligibility,
    hold_decision,
    legacy_brand_allowlist_configured,
    record_content_route_decision,
)

if TYPE_CHECKING:
    from service_container import ServiceContainer
    from services.job_service import JobService

logger = logging.getLogger("kanyoza.scheduler.brand")

_failed_emits: int = 0
_failed_emits_lock = threading.Lock()


# ═══════════════════════════════════════════════════════════════════════════
# v4.0 — DISTRIBUTED LOCK (Redis + Thread fallback)
# ═══════════════════════════════════════════════════════════════════════════

# DistributedLock moved to core.distributed_lock (honest DEGRADED_LOCAL mode)
from core.distributed_lock import DistributedLock, LockMode  # noqa: E402


# ═══════════════════════════════════════════════════════════════════════════
# HELPERS
# ═══════════════════════════════════════════════════════════════════════════


def _brand_status_value(brand: Any) -> str:
    """Return a brand's status as a lowercase string.

    BrandStatus is a str-subclass enum. `str(BrandStatus.ACTIVE)` returns
    'BrandStatus.ACTIVE', not 'active', because Enum's __str__ wins over
    the str subclass's. The only reliable primitive is `.value`.
    """
    raw = getattr(brand, "status", "")
    if hasattr(raw, "value"):
        return str(raw.value).lower()
    return str(raw or "").lower()


def _brand_publish_platform(brand: Any) -> str:
    """Resolve the configured primary platform, preserving legacy Facebook defaults."""
    explicit = getattr(brand, "platform", None)
    metadata = getattr(brand, "metadata", None)
    configured = None
    if isinstance(metadata, dict):
        configured = metadata.get("primary_platform") or metadata.get("platform")
    value = explicit or configured or "facebook"
    value = getattr(value, "value", value)
    return str(value).strip().lower() or "facebook"

_SCHEDULED_CONTENT_SOURCES = frozenset(
    {"scheduled", "queued_retry", "dead_letter_retry"}
)


def _director_content_route_decision(
    brand: Any,
    *,
    entry_point: str,
    phase: str = "scheduler",
    workspace_id: Any = None,
) -> ContentRouteDecision:
    """Resolve and record universal content-routing eligibility for a brand.

    Eligibility comes from the workspace-scoped active brand record, never a
    brand-ID allowlist. It is not publishing authority.
    """
    decision = evaluate_brand_content_eligibility(
        brand,
        workspace_id=(
            workspace_id if workspace_id is not None
            else getattr(brand, "workspace_id", None)
        ),
        entry_point=entry_point,
        phase=phase,
    )
    record_content_route_decision(decision)
    return decision


def _coerce_date(value):
    """Return a `date` from a date/datetime/ISO string; None otherwise."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None


def _coerce_int(value):
    """Return an int from an int/str; None for None; raise otherwise."""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError(f"Cannot coerce {value!r} to int")


def _slot_from_scheduled_for(value: Any, tz) -> Optional[tuple[date, int]]:
    """Derive a brand-local ``(date, hour)`` slot from a scheduled timestamp."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        parsed = datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    try:
        local = parsed.astimezone(tz)
    except Exception:
        return None
    return local.date(), local.hour


def _job_call(service, method: str, *args, **kwargs):
    """Run JobService async API from legacy synchronous scheduler threads."""
    coro = getattr(service, method)(*args, **kwargs)
    if not asyncio.iscoroutine(coro):
        return coro
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    box = {}

    def runner():
        try:
            box["value"] = asyncio.run(coro)
        except BaseException as exc:
            box["error"] = exc

    t = threading.Thread(target=runner, daemon=True)
    t.start()
    t.join()
    if "error" in box:
        raise box["error"]
    return box.get("value")


def _run_awaitable_sync(maybe_awaitable):
    """Run an awaitable to completion from a synchronous context."""
    import inspect
    if not inspect.isawaitable(maybe_awaitable):
        return maybe_awaitable
    try:
        return asyncio.run(maybe_awaitable)
    except RuntimeError as loop_exc:
        if "running event loop" not in str(loop_exc):
            raise
        box: dict = {}

        def runner():
            try:
                box["value"] = asyncio.run(maybe_awaitable)
            except BaseException as exc:
                box["error"] = exc

        t = threading.Thread(target=runner, daemon=True)
        t.start()
        t.join()
        if "error" in box:
            raise box["error"]
        return box.get("value")


# ═══════════════════════════════════════════════════════════════════════════
# v4.0 — DEAD LETTER QUEUE
# ═══════════════════════════════════════════════════════════════════════════


class DeadLetterQueueCountCache:
    """Thread-safe TTL cache for the process-wide publish-failure DLQ count.

    The count query is global (``kind = 'publish_failure'``, no tenant filter),
    but every brand scheduler asked it separately on every status/health read,
    which is the ``count='exact'`` statement behind ~1.76M calls in
    pg_stat_statements. The count is observability data, never execution
    authority, so a bounded staleness window is safe.

    A failed read keeps the last good number and re-arms a much shorter error
    window, so an outage neither hammers the database nor hides recovery.
    """

    DEFAULT_TTL_SECONDS = 30.0
    DEFAULT_ERROR_TTL_SECONDS = 5.0

    def __init__(
        self,
        ttl_seconds: Optional[float] = None,
        error_ttl_seconds: Optional[float] = None,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.ttl_seconds = max(
            0.0,
            float(self.DEFAULT_TTL_SECONDS if ttl_seconds is None else ttl_seconds),
        )
        self.error_ttl_seconds = max(
            0.0,
            float(self.DEFAULT_ERROR_TTL_SECONDS if error_ttl_seconds is None else error_ttl_seconds),
        )
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        # (recorded_at, value, ttl_seconds)
        self._entry: Optional[tuple] = None
        self.hits = 0
        self.misses = 0
        self.errors = 0

    def get(self) -> Optional[int]:
        """Return the cached count while it is still within its window."""
        with self._lock:
            entry = self._entry
            if entry is None:
                self.misses += 1
                return None
            recorded_at, value, ttl = entry
            if (self._clock() - recorded_at) >= ttl:
                self.misses += 1
                return None
            self.hits += 1
            return value

    def last_known(self) -> Optional[int]:
        """Last successfully read count, regardless of age."""
        with self._lock:
            return self._entry[1] if self._entry is not None else None

    def record_success(self, value: int) -> None:
        with self._lock:
            self._entry = (self._clock(), int(value), self.ttl_seconds)
            self.errors = 0

    def record_error(self) -> None:
        """Serve the last good number briefly, then retry the database."""
        with self._lock:
            self.errors += 1
            if self._entry is None:
                return
            self._entry = (self._clock(), self._entry[1], self.error_ttl_seconds)

    def reset(self) -> None:
        with self._lock:
            self._entry = None
            self.hits = 0
            self.misses = 0
            self.errors = 0


_DLQ_COUNT_CACHE = DeadLetterQueueCountCache()


def get_dead_letter_count_cache() -> DeadLetterQueueCountCache:
    """Process-wide cache shared by every brand scheduler's DLQ."""
    return _DLQ_COUNT_CACHE


class DeadLetterQueue:
    """Durable publish-failure queue with lease-based claims and bounded retries.

    The production table schema remains unchanged: id, kind, payload, error,
    workspace_id, created_at. Claim ownership and retry lifecycle metadata are
    stored inside the existing JSONB payload.
    """

    MAX_RETRY_ATTEMPTS = 5
    BASE_RETRY_SECONDS = 6 * 60 * 60
    MAX_RETRY_SECONDS = 72 * 60 * 60
    CLAIM_LEASE_SECONDS = 30 * 60

    def __init__(
        self,
        supabase_client: Any = None,
        file_path: str = "/tmp/dead_letter_queue.json",
        max_memory_entries: int = 1000,
        count_cache: Optional[DeadLetterQueueCountCache] = None,
    ):
        self.supabase = supabase_client
        self.file_path = file_path
        self._memory_queue: deque = deque(maxlen=max_memory_entries)
        self._lock = threading.RLock()
        self._count_cache = count_cache if count_cache is not None else _DLQ_COUNT_CACHE

    @staticmethod
    def _extract_meta(entry: dict) -> dict:
        payload = entry.get("payload")
        meta = dict(payload) if isinstance(payload, dict) else {}
        for key in ("retry_count", "next_retry_at", "brand_id"):
            if key not in meta and key in entry:
                meta[key] = entry[key]
        return meta

    @staticmethod
    def _parse_utc(value: Any) -> Optional[datetime]:
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _is_ready(entry: dict, now: datetime) -> bool:
        meta = DeadLetterQueue._extract_meta(entry)
        if meta.get("retry_exhausted") is True or meta.get("terminal_at"):
            return False

        claimed_until = meta.get("claim_expires_at")
        if claimed_until:
            expiry = DeadLetterQueue._parse_utc(claimed_until)
            # A malformed lease is not safe to steal; leave it for inspection.
            if expiry is None or expiry > now:
                return False

        retry_at = meta.get("next_retry_at")
        if not retry_at:
            return True
        due_at = DeadLetterQueue._parse_utc(retry_at)
        # Fail closed on malformed retry timestamps rather than retrying early.
        return due_at is not None and due_at <= now

    def _claim_supabase_entry(self, entry: dict, now: datetime) -> Optional[dict]:
        entry_id = entry.get("id")
        if entry_id is None or not self._is_ready(entry, now):
            return None
        old_payload = entry.get("payload")
        old_payload = dict(old_payload) if isinstance(old_payload, dict) else {}
        old_meta = self._extract_meta(entry)

        claimed_payload = dict(old_payload)
        token = uuid.uuid4().hex
        claimed_payload["claim_token"] = token
        claimed_payload["claim_expires_at"] = (
            now + timedelta(seconds=self.CLAIM_LEASE_SECONDS)
        ).isoformat()

        query = (
            self.supabase.table("dead_letter_queue")
            .update({"payload": claimed_payload})
            .eq("id", entry_id)
        )
        # Compare-and-swap the previous claim token. Exactly one worker can
        # replace a null/expired token with its own lease.
        old_token = old_meta.get("claim_token")
        if old_token:
            query = query.eq("payload->>claim_token", str(old_token))
        else:
            query = query.is_("payload->>claim_token", "null")

        result = query.select("*").execute()
        rows = getattr(result, "data", None) or []
        return dict(rows[0]) if rows else None

    def _claim_local_entry(self, entry: dict, now: datetime) -> Optional[dict]:
        if not self._is_ready(entry, now):
            return None
        claimed = dict(entry)
        payload = self._extract_meta(entry)
        payload["claim_token"] = uuid.uuid4().hex
        payload["claim_expires_at"] = (
            now + timedelta(seconds=self.CLAIM_LEASE_SECONDS)
        ).isoformat()
        claimed["payload"] = payload
        return claimed

    def _update_claimed_entry(
        self,
        entry: dict,
        payload: dict,
        *,
        error: Optional[str] = None,
    ) -> bool:
        entry_id = entry.get("id")
        if entry_id is None:
            return False
        current_meta = self._extract_meta(entry)
        claim_token = current_meta.get("claim_token")
        updates: dict[str, Any] = {"payload": dict(payload)}
        if error is not None:
            updates["error"] = error
        updated = False

        with self._lock:
            if self.supabase:
                try:
                    query = (
                        self.supabase.table("dead_letter_queue")
                        .update(updates)
                        .eq("id", entry_id)
                    )
                    if claim_token:
                        query = query.eq(
                            "payload->>claim_token", str(claim_token)
                        )
                    else:
                        query = query.is_("payload->>claim_token", "null")
                    result = query.select("id").execute()
                    updated = bool(getattr(result, "data", None))
                except Exception as exc:
                    logger.warning(
                        "DLQ update failed for entry %s: %s", entry_id, exc
                    )

            if os.path.exists(self.file_path):
                try:
                    with open(self.file_path, "r") as handle:
                        existing = json.load(handle)
                    changed = False
                    for index, item in enumerate(existing):
                        if str(item.get("id")) != str(entry_id):
                            continue
                        item_meta = self._extract_meta(item)
                        if claim_token and item_meta.get("claim_token") != claim_token:
                            continue
                        existing[index] = {**item, **updates}
                        changed = True
                        break
                    if changed:
                        with open(self.file_path, "w") as handle:
                            json.dump(existing, handle, indent=2, default=str)
                        updated = True
                except Exception as exc:
                    logger.warning(
                        "DLQ file update failed for entry %s: %s", entry_id, exc
                    )

            new_queue = deque(maxlen=self._memory_queue.maxlen)
            for item in self._memory_queue:
                if str(item.get("id")) == str(entry_id):
                    item_meta = self._extract_meta(item)
                    if not claim_token or item_meta.get("claim_token") == claim_token:
                        new_queue.append({**item, **updates})
                        updated = True
                        continue
                new_queue.append(item)
            self._memory_queue = new_queue
        return updated

    def push(
        self,
        brand_id: str,
        error: str,
        payload: dict,
        retry_count: int = 0,
        *,
        workspace_id: Optional[str] = None,
    ) -> None:
        original_payload = dict(payload or {})
        payload_with_meta = dict(original_payload)
        payload_with_meta["brand_id"] = brand_id
        payload_with_meta["retry_count"] = max(0, int(retry_count))
        payload_with_meta["next_retry_at"] = (
            datetime.now(timezone.utc) + timedelta(seconds=self.BASE_RETRY_SECONDS)
        ).isoformat()
        payload_with_meta.pop("claim_token", None)
        payload_with_meta.pop("claim_expires_at", None)
        payload_with_meta.pop("retry_exhausted", None)
        payload_with_meta.pop("terminal_at", None)

        resolved_workspace = (
            workspace_id
            or original_payload.get("workspace_id")
            or ""
        )
        db_entry = {
            "kind": "publish_failure",
            "workspace_id": resolved_workspace,
            "payload": payload_with_meta,
            "error": error,
        }
        flat_entry = {
            **db_entry,
            "id": uuid.uuid4().hex,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }

        with self._lock:
            if self.supabase:
                try:
                    self.supabase.table("dead_letter_queue").insert(db_entry).execute()
                    return
                except Exception as exc:
                    logger.warning(
                        "DLQ Supabase insert failed, falling back to file: %s", exc
                    )

            try:
                existing = []
                if os.path.exists(self.file_path):
                    with open(self.file_path, "r") as handle:
                        existing = json.load(handle)
                existing.append(flat_entry)
                with open(self.file_path, "w") as handle:
                    json.dump(existing, handle, indent=2, default=str)
                return
            except Exception as exc:
                logger.warning("DLQ file write failed, falling back to memory: %s", exc)

            self._memory_queue.append(flat_entry)

    def pop_retryable(
        self,
        limit: int = 10,
        *,
        brand_id: Optional[str] = None,
        workspace_id: Optional[str] = None,
    ) -> List[dict]:
        """Claim due entries for exactly one tenant brand and workspace."""
        if not brand_id or not str(brand_id).strip():
            logger.error("DLQ retrieval refused without a brand_id")
            return []
        if not workspace_id or not str(workspace_id).strip():
            logger.error("DLQ retrieval refused without a workspace_id")
            return []
        now = datetime.now(timezone.utc)
        retryable: List[dict] = []
        seen_ids: set[str] = set()

        def add_claimed(entry: Optional[dict]) -> None:
            if not entry or len(retryable) >= limit:
                return
            entry_id = str(entry.get("id"))
            if entry_id in seen_ids:
                return
            seen_ids.add(entry_id)
            retryable.append(entry)

        with self._lock:
            if self.supabase:
                try:
                    # Page a bounded window instead of repeatedly inspecting
                    # only the oldest rows. Old delayed entries must not starve
                    # newer entries that are already due.
                    page_size = 500
                    max_scan_rows = 5000
                    scanned = 0
                    last_id = None
                    while scanned < max_scan_rows and len(retryable) < limit:
                        query = (
                            self.supabase.table("dead_letter_queue")
                            .select("*")
                            .eq("kind", "publish_failure")
                        )
                        query = (
                            query
                            .eq("payload->>brand_id", str(brand_id))
                            .eq("workspace_id", str(workspace_id))
                            .order("id", desc=False)
                            .limit(page_size)
                        )
                        if last_id is not None:
                            query = query.gt("id", last_id)
                        result = query.execute()
                        rows = result.data or []
                        if not rows:
                            break
                        for row in rows:
                            if len(retryable) >= limit:
                                break
                            row_meta = self._extract_meta(dict(row))
                            if brand_id and str(row_meta.get("brand_id") or "") != str(brand_id):
                                continue
                            if workspace_id and str(row.get("workspace_id") or "") != str(workspace_id):
                                continue
                            if self._is_ready(dict(row), now):
                                try:
                                    add_claimed(
                                        self._claim_supabase_entry(dict(row), now)
                                    )
                                except Exception as exc:
                                    logger.warning(
                                        "DLQ claim failed for entry %s: %s",
                                        row.get("id"), exc,
                                    )
                        scanned += len(rows)
                        next_id = rows[-1].get("id")
                        if next_id is None or (
                            last_id is not None and next_id <= last_id
                        ):
                            logger.error(
                                "DLQ pagination did not advance; stopping bounded scan"
                            )
                            break
                        last_id = next_id
                        if len(rows) < page_size:
                            break
                except Exception as exc:
                    logger.warning("DLQ Supabase read failed: %s", exc)

            if len(retryable) < limit and os.path.exists(self.file_path):
                try:
                    with open(self.file_path, "r") as handle:
                        existing = json.load(handle)
                    changed = False
                    for index, item in enumerate(existing):
                        if len(retryable) >= limit:
                            break
                        if str(item.get("id")) in seen_ids:
                            continue
                        item_meta = self._extract_meta(dict(item))
                        if brand_id and str(item_meta.get("brand_id") or "") != str(brand_id):
                            continue
                        if workspace_id and str(item.get("workspace_id") or "") != str(workspace_id):
                            continue
                        claimed = self._claim_local_entry(dict(item), now)
                        if claimed:
                            existing[index] = claimed
                            changed = True
                            add_claimed(claimed)
                    if changed:
                        with open(self.file_path, "w") as handle:
                            json.dump(existing, handle, indent=2, default=str)
                except Exception as exc:
                    logger.warning("DLQ file read/claim failed: %s", exc)

            if len(retryable) < limit:
                new_queue = deque(maxlen=self._memory_queue.maxlen)
                for item in self._memory_queue:
                    if len(retryable) >= limit or str(item.get("id")) in seen_ids:
                        new_queue.append(item)
                        continue
                    item_meta = self._extract_meta(dict(item))
                    if brand_id and str(item_meta.get("brand_id") or "") != str(brand_id):
                        new_queue.append(item)
                        continue
                    if workspace_id and str(item.get("workspace_id") or "") != str(workspace_id):
                        new_queue.append(item)
                        continue
                    claimed = self._claim_local_entry(dict(item), now)
                    if claimed:
                        new_queue.append(claimed)
                        add_claimed(claimed)
                    else:
                        new_queue.append(item)
                self._memory_queue = new_queue

        return retryable

    def defer(
        self,
        entry: dict,
        reason: str,
        *,
        delay_seconds: int = 300,
    ) -> bool:
        """Release a claimed row for a later retry without consuming an attempt."""
        payload = self._extract_meta(entry)
        payload.pop("claim_token", None)
        payload.pop("claim_expires_at", None)
        payload["last_defer_reason"] = str(reason)[:500]
        payload["next_retry_at"] = (
            datetime.now(timezone.utc) + timedelta(seconds=max(1, delay_seconds))
        ).isoformat()
        return self._update_claimed_entry(entry, payload, error=str(reason))

    def reschedule(
        self,
        entry: dict,
        reason: str,
        *,
        delay_seconds: Optional[int] = None,
    ) -> bool:
        """Record one failed recovery attempt with capped exponential backoff."""
        payload = self._extract_meta(entry)
        attempts = max(0, int(payload.get("retry_count", 0) or 0)) + 1
        payload["retry_count"] = attempts
        payload.pop("claim_token", None)
        payload.pop("claim_expires_at", None)
        payload["last_retry_error"] = str(reason)[:500]

        if attempts >= self.MAX_RETRY_ATTEMPTS:
            payload["retry_exhausted"] = True
            payload["terminal_at"] = datetime.now(timezone.utc).isoformat()
            payload["terminal_reason"] = "dead_letter_retry_limit_reached"
            payload.pop("next_retry_at", None)
        else:
            delay = delay_seconds
            if delay is None:
                delay = min(
                    self.BASE_RETRY_SECONDS * (2 ** max(0, attempts - 1)),
                    self.MAX_RETRY_SECONDS,
                )
            payload["next_retry_at"] = (
                datetime.now(timezone.utc) + timedelta(seconds=max(1, delay))
            ).isoformat()
        return self._update_claimed_entry(entry, payload, error=str(reason))

    def resolve(self, entry: dict, reason: str) -> bool:
        """Keep a terminal audit record but make it ineligible for automatic retry."""
        payload = self._extract_meta(entry)
        payload.pop("claim_token", None)
        payload.pop("claim_expires_at", None)
        payload.pop("next_retry_at", None)
        payload["retry_exhausted"] = True
        payload["terminal_at"] = datetime.now(timezone.utc).isoformat()
        payload["terminal_reason"] = str(reason)[:500]
        return self._update_claimed_entry(entry, payload, error=str(reason))

    def ack(self, entry_id) -> bool:
        removed = False
        entry = entry_id if isinstance(entry_id, dict) else None
        resolved_id = entry.get("id") if entry is not None else entry_id
        entry_id_str = str(resolved_id)
        with self._lock:
            if self.supabase:
                try:
                    query = (
                        self.supabase.table("dead_letter_queue")
                        .delete()
                        .eq("id", resolved_id)
                    )
                    # A claimed worker may only acknowledge its own lease.
                    # Legacy/non-claimed callers retain the original ID delete.
                    token = (
                        self._extract_meta(entry).get("claim_token")
                        if entry is not None else None
                    )
                    if token:
                        query = query.eq("payload->>claim_token", str(token))
                    result = query.select("id").execute()
                    if getattr(result, "data", None):
                        removed = True
                except Exception as exc:
                    logger.warning("DLQ Supabase delete failed: %s", exc)

            if os.path.exists(self.file_path):
                try:
                    with open(self.file_path, "r") as handle:
                        existing = json.load(handle)
                    remaining = [
                        item for item in existing
                        if str(item.get("id")) != entry_id_str
                    ]
                    if len(remaining) != len(existing):
                        with open(self.file_path, "w") as handle:
                            json.dump(remaining, handle, indent=2, default=str)
                        removed = True
                except Exception as exc:
                    logger.warning("DLQ file ack failed: %s", exc)

            before = len(self._memory_queue)
            self._memory_queue = deque(
                (item for item in self._memory_queue if str(item.get("id")) != entry_id_str),
                maxlen=self._memory_queue.maxlen,
            )
            if len(self._memory_queue) != before:
                removed = True
        return removed

    def get_count(self) -> int:
        """Publish-failure depth, served from a short-lived process-wide cache.

        This is observability data, not execution authority: nothing in the
        scheduler's admission, claim or publish decisions reads it.
        """
        cached = self._count_cache.get()
        if cached is not None:
            return cached
        if self.supabase:
            try:
                result = (
                    self.supabase.table("dead_letter_queue")
                    .select("id", count="exact")
                    .eq("kind", "publish_failure")
                    .execute()
                )
                count = getattr(result, "count", None)
                if count is not None:
                    self._count_cache.record_success(int(count))
                    return int(count)
            except Exception as exc:
                logger.debug("DLQ count via Supabase failed: %s", exc)
                self._count_cache.record_error()
                last_known = self._count_cache.last_known()
                if last_known is not None:
                    # The last durable number is a better health signal than a
                    # per-brand local fallback during a read outage.
                    return int(last_known)

        count = len(self._memory_queue)
        if os.path.exists(self.file_path):
            try:
                with open(self.file_path, "r") as handle:
                    count += len(json.load(handle))
            except Exception:
                pass
        return count


# ═══════════════════════════════════════════════════════════════════════════
# v4.0 — CIRCUIT BREAKER WITH HALF-OPEN PROBING
# ═══════════════════════════════════════════════════════════════════════════


class SupabaseCircuitBreaker:
    def __init__(
        self,
        failure_threshold: int = 5,
        cooldown_seconds: float = 60.0,
        half_open_max_probes: int = 2,
    ):
        self.failure_threshold = failure_threshold
        self.cooldown_seconds = cooldown_seconds
        self.half_open_max_probes = half_open_max_probes
        self._failure_count = 0
        self._state = "CLOSED"
        self._last_failure_time = 0.0
        self._half_open_probes = 0
        self._lock = threading.RLock()
        self.state_history: deque = deque(maxlen=100)

    @property
    def is_open(self) -> bool:
        with self._lock:
            if self._state == "CLOSED":
                return False
            if self._state == "OPEN":
                if time.monotonic() - self._last_failure_time >= self.cooldown_seconds:
                    self._state = "HALF_OPEN"
                    self._half_open_probes = 0
                    self._record_state_transition("OPEN", "HALF_OPEN")
                    logger.info("Circuit breaker: OPEN → HALF_OPEN")
                    return False
                return True
            if self._state == "HALF_OPEN":
                if self._half_open_probes < self.half_open_max_probes:
                    return False
                return True
            return False

    def record_success(self) -> None:
        with self._lock:
            if self._state == "HALF_OPEN":
                self._half_open_probes += 1
                if self._half_open_probes >= self.half_open_max_probes:
                    self._state = "CLOSED"
                    self._failure_count = 0
                    self._record_state_transition("HALF_OPEN", "CLOSED")
                    logger.info("Circuit breaker: HALF_OPEN → CLOSED")
            elif self._state == "CLOSED":
                self._failure_count = 0

    def record_failure(self) -> None:
        with self._lock:
            self._failure_count += 1
            self._last_failure_time = time.monotonic()
            if self._state == "HALF_OPEN":
                self._state = "OPEN"
                self._record_state_transition("HALF_OPEN", "OPEN")
                logger.warning("Circuit breaker: HALF_OPEN → OPEN (probe failed)")
            elif self._failure_count >= self.failure_threshold and self._state == "CLOSED":
                self._state = "OPEN"
                self._record_state_transition("CLOSED", "OPEN")
                logger.error("Circuit breaker: CLOSED → OPEN (%d failures)", self._failure_count)

    def _record_state_transition(self, from_state: str, to_state: str) -> None:
        self.state_history.append({
            "from": from_state,
            "to": to_state,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })

    @property
    def state(self) -> str:
        with self._lock:
            return self._state


# ═══════════════════════════════════════════════════════════════════════════
# v4.0 — METRICS COLLECTOR
# ═══════════════════════════════════════════════════════════════════════════


class SchedulerMetrics:
    def __init__(self):
        self._lock = threading.RLock()
        self.posts_published_total = 0
        self.posts_failed_total = 0
        self.retry_attempts_total = 0
        self.circuit_breaker_trips = 0
        self.dead_letter_entries = 0
        self.publish_latency_ms: deque = deque(maxlen=500)
        self.success_rate_5m: deque = deque(maxlen=300)
        self.success_rate_1h: deque = deque(maxlen=3600)

    def record_publish_success(self, duration_ms: float) -> None:
        with self._lock:
            self.posts_published_total += 1
            self.publish_latency_ms.append(duration_ms)
            self.success_rate_5m.append((time.monotonic(), True))
            self.success_rate_1h.append((time.monotonic(), True))

    def record_publish_failure(self, duration_ms: float = 0) -> None:
        with self._lock:
            self.posts_failed_total += 1
            self.success_rate_5m.append((time.monotonic(), False))
            self.success_rate_1h.append((time.monotonic(), False))

    def get_success_rate(self, window_seconds: float = 300) -> float:
        with self._lock:
            now = time.monotonic()
            entries = [s for t, s in self.success_rate_5m if now - t <= window_seconds]
            if not entries:
                return 1.0
            return sum(entries) / len(entries)

    def get_p95_latency(self) -> float:
        with self._lock:
            if not self.publish_latency_ms:
                return 0.0
            data = sorted(self.publish_latency_ms)
            idx = int(len(data) * 0.95)
            return data[min(idx, len(data) - 1)]

    def to_prometheus(self) -> str:
        with self._lock:
            return (
                f"# HELP scheduler_posts_published_total Total published posts\n"
                f"# TYPE scheduler_posts_published_total counter\n"
                f"scheduler_posts_published_total {self.posts_published_total}\n"
                f"# HELP scheduler_posts_failed_total Total failed posts\n"
                f"# TYPE scheduler_posts_failed_total counter\n"
                f"scheduler_posts_failed_total {self.posts_failed_total}\n"
                f"# HELP scheduler_success_rate_5m Success rate in last 5 minutes\n"
                f"# TYPE scheduler_success_rate_5m gauge\n"
                f"scheduler_success_rate_5m {self.get_success_rate(300):.4f}\n"
                f"# HELP scheduler_p95_latency_ms P95 publish latency\n"
                f"# TYPE scheduler_p95_latency_ms gauge\n"
                f"scheduler_p95_latency_ms {self.get_p95_latency():.2f}\n"
                f"# HELP scheduler_dead_letter_entries Dead letter queue entries\n"
                f"# TYPE scheduler_dead_letter_entries gauge\n"
                f"scheduler_dead_letter_entries {self.dead_letter_entries}\n"
            )


# ═══════════════════════════════════════════════════════════════════════════
# v4.0 — RETRY WITH BACKOFF
# ═══════════════════════════════════════════════════════════════════════════


def retry_with_backoff(fn, max_retries: int = 2, base_delay: float = 1.0):
    for attempt in range(max_retries + 1):
        try:
            return fn()
        except Exception as e:
            if attempt == max_retries:
                raise
            delay = base_delay * (2 ** attempt) + random.uniform(0, 0.5)
            logger.warning(
                "Retry %d/%d in %.2fs: %s",
                attempt + 1, max_retries, delay, e,
            )
            time.sleep(delay)


# Deterministic content/validation failures must not be retried unchanged.
_DETERMINISTIC_WORKFLOW_FAILURE_CODES = {
    "AI_VALIDATION_ERROR",
    "content_validation_failed",
    "editorial_quality_gate_rejected",
    # A verified/promoted source or eligible lightweight passage is a
    # content prerequisite, not a transient provider/database outage.
    "new_nature_scripture_context_unavailable",
}


def _is_ai_provider_outage(failure_evidence: dict) -> bool:
    """Recognize provider availability/quota failures without masking other failures."""
    failed_steps = (failure_evidence or {}).get("failed_steps") or []
    provider_names = ("gemini", "google ai", "cloudflare ai", "openai", "anthropic")
    availability_terms = (
        "http 429", "status 429", "http 503", "status 503",
        "rate limit", "rate-limit", "quota", "resource exhausted",
        "provider unavailable", "service unavailable", "overloaded",
    )
    for step in failed_steps:
        if not isinstance(step, dict):
            continue
        evidence = " ".join(
            str(step.get(key) or "")
            for key in ("step", "step_name", "error_code", "error", "message", "details")
        ).lower()
        has_provider = any(name in evidence for name in provider_names)
        has_availability = any(term in evidence for term in availability_terms)
        is_ai_step = any(term in evidence for term in ("generate", "generation", "llm", "ai_provider"))
        if has_availability and (has_provider or is_ai_step):
            return True
    return False


def _workflow_failure_is_retryable(failure_evidence: dict) -> bool:
    """Keep deterministic validation and provider outages out of retry storms."""
    failed_steps = (failure_evidence or {}).get("failed_steps") or []
    if not failed_steps or _is_ai_provider_outage(failure_evidence):
        return False
    return not any(
        str(step.get("error_code") or "").strip() in _DETERMINISTIC_WORKFLOW_FAILURE_CODES
        for step in failed_steps
        if isinstance(step, dict)
    )


# ═══════════════════════════════════════════════════════════════════════════
# DASHBOARD EVENT EMITTER
# ═══════════════════════════════════════════════════════════════════════════


def _emit_dashboard_event(
    event_name: str,
    payload: dict,
    loop: Optional[asyncio.AbstractEventLoop] = None,
) -> None:
    global _failed_emits

    try:
        from core.socket_server import emit_to_dashboard

        if loop is not None:
            asyncio.run_coroutine_threadsafe(
                emit_to_dashboard(event_name, payload), loop
            )
            return

        try:
            loop = asyncio.get_running_loop()
            asyncio.run_coroutine_threadsafe(
                emit_to_dashboard(event_name, payload), loop
            )
        except RuntimeError:
            raise

    except RuntimeError:
        with _failed_emits_lock:
            _failed_emits += 1
            count = _failed_emits
        if count == 1 or count % 100 == 0:
            logger.warning(
                "Dashboard event '%s' lost (no event loop). Total dropped: %d",
                event_name, count,
            )
    except Exception as exc:
        logger.debug("emit_dashboard_event error (%s): %s", event_name, exc)


# ═══════════════════════════════════════════════════════════════════════════
# BRAND SCHEDULER v4.0
# ═══════════════════════════════════════════════════════════════════════════


class BrandScheduler:
    """Handles automated + manual posting for a single brand."""

    MAX_CONCURRENT_PUBLISHES = 3

    def __init__(
        self,
        brand: Brand,
        ai_profile: Optional[AIProfile],
        container: "ServiceContainer",
        job_service: Optional["JobService"] = None,
        event_bus=None,
        event_loop=None,
        supabase_client: Any = None,
        redis_client: Any = None,
    ) -> None:
        self.brand = brand
        self.ai_profile = ai_profile
        self._container = container
        self._job_service = job_service
        self._event_bus = event_bus
        self._event_loop = event_loop
        self._running = False
        self._thread = None
        self._stop_event = threading.Event()
        self._worker_id = f"scheduler:{brand.id}:{uuid.uuid4().hex}"

        self.timezone_name = getattr(brand, "timezone", None) or "UTC"
        try:
            from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
            self.timezone = ZoneInfo(self.timezone_name)
        except ZoneInfoNotFoundError:
            logger.warning(
                "Brand '%s': invalid timezone '%s' — falling back to UTC",
                brand.name, self.timezone_name,
            )
            self.timezone = timezone.utc
        except Exception:
            self.timezone = timezone.utc

        self._supabase_circuit = SupabaseCircuitBreaker()

        # Preserve the global publishing mutex and its cross-brand backpressure
        # policy. An owner-token heartbeat renews a live lease; the short TTL
        # bounds crash recovery instead of leaving the mutex held for 30 minutes.
        self._distributed_lock = DistributedLock(
            name="global:publish",
            redis_client=redis_client,
            timeout_seconds=60,
            allow_local_fallback=False,
            auto_renew=True,
            renew_interval_seconds=15,
        )

        self._publish_semaphore = threading.Semaphore(
            self.MAX_CONCURRENT_PUBLISHES
        )

        self._dead_letter_queue = DeadLetterQueue(
            supabase_client=supabase_client,
            file_path=f"/tmp/dead_letter_{brand.id}.json",
        )

        self._metrics = SchedulerMetrics()

        self._manual_trigger_keys: dict[str, float] = {}
        self._manual_trigger_lock = threading.Lock()

        self._fired_slots: set = set()
        self._published_keys: set = set()
        self._publish_lock = threading.Lock()

        schedule = self.brand.posting_schedule or {}
        self.content_hours = schedule.get("content_hours", [])
        self.max_posts_per_day = schedule.get(
            "max_posts_per_day", len(self.content_hours)
        )
        self.post_interval_hours = schedule.get("post_interval_hours")

        self._pipeline_status: dict = {
            "status": "idle", "current_step": "", "progress": 0,
            "topic": "", "platforms": [],
        }
        self._posts_published = 0
        self._posts_failed = 0

    def _emit(self, event_name: str, payload: dict) -> bool:
        """Publish a tenant-scoped event and report durable bus acknowledgement.

        Scheduler callbacks run on a worker thread; async bus publication is
        submitted to the bus-owning application loop. A same-loop scheduled
        task cannot prove persistence synchronously and therefore returns False.
        """
        if not self._event_bus:
            return False

        workspace_id = str(getattr(self.brand, "workspace_id", "") or "").strip()
        brand_id = str(getattr(self.brand, "id", "") or "").strip()
        if not workspace_id or workspace_id.lower() in {"default", "unbound", "platform"} or not brand_id:
            logger.error(
                "[%s] Refusing scheduler event %s: concrete brand/workspace identity unavailable",
                self.brand.name, event_name,
            )
            return False
        scoped_payload = dict(payload or {})
        for key, trusted_value in (("workspace_id", workspace_id), ("brand_id", brand_id)):
            supplied_value = scoped_payload.get(key)
            if supplied_value not in (None, "", trusted_value):
                logger.error(
                    "[%s] Refusing scheduler event %s: %s scope mismatch",
                    self.brand.name, event_name, key,
                )
                return False
            scoped_payload[key] = trusted_value

        try:
            if hasattr(self._event_bus, "publish_event"):
                result = self._event_bus.publish_event(event_name, scoped_payload)
            elif hasattr(self._event_bus, "publish"):
                result = self._event_bus.publish(event_name, scoped_payload)
            elif hasattr(self._event_bus, "emit"):
                result = self._event_bus.emit(event_name, scoped_payload)
            else:
                logger.warning(
                    "[%s] Event bus has no supported publish method for %s",
                    self.brand.name, event_name,
                )
                return False

            import inspect
            if not inspect.isawaitable(result):
                return bool(result)

            loop = self._event_loop
            if loop is None or loop.is_closed() or not loop.is_running():
                close = getattr(result, "close", None)
                if close is not None:
                    close()
                logger.error(
                    "[%s] Cannot dispatch scheduler event %s: owner event loop unavailable",
                    self.brand.name, event_name,
                )
                return False

            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None

            if running_loop is loop:
                task = loop.create_task(result)

                def _report_task_error(done_task):
                    if done_task.cancelled():
                        return
                    try:
                        done_task.result()
                    except Exception:
                        logger.exception(
                            "[%s] Scheduler event publication failed: %s",
                            self.brand.name, event_name,
                        )

                task.add_done_callback(_report_task_error)
                return False

            future = asyncio.run_coroutine_threadsafe(result, loop)
            acknowledged = future.result(timeout=10.0)
            return bool(acknowledged)
        except Exception:
            logger.exception(
                "[%s] Scheduler event dispatch failed: %s",
                self.brand.name, event_name,
            )
            return False

    def _emit_dashboard(self, event_name: str, payload: dict) -> None:
        _emit_dashboard_event(event_name, payload, loop=self._event_loop)

    def _notify_webhooks(self, event: str, payload: dict) -> None:
        webhook_urls = getattr(self.brand, "webhook_urls", []) or []
        for url in webhook_urls:
            try:
                import requests
                requests.post(
                    url,
                    json={"event": event, **payload},
                    timeout=5,
                )
            except Exception as exc:
                logger.debug(
                    "Webhook '%s' failed: %s", url, exc,
                )

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        logger.info(
            "BrandScheduler v4.0: started for '%s' — %d content slots (tz=%s)",
            self.brand.name, len(self.content_hours),
            self.timezone_name,
        )

    def stop(self) -> None:
        self._running = False
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)

    def _sleep(self, seconds: float) -> None:
        self._stop_event.wait(timeout=seconds)

    def _run(self) -> None:
        # One-time operator-directed recovery for a lease whose owning process
        # was terminated during a deploy. The fingerprint and TTL ceiling must
        # both match; a fresh lock from a live publisher is never removed.
        expected_fingerprint = os.getenv(
            "KDO_RECOVER_ORPHANED_PUBLISH_LOCK_FINGERPRINT", ""
        ).strip()
        if expected_fingerprint:
            recovered = self._distributed_lock.release_if_fingerprint(
                expected_fingerprint,
                max_ttl_seconds=1200,
            )
            logger.warning(
                "BrandScheduler '%s': orphaned publish lock recovery result=%s fingerprint=%s",
                self.brand.name,
                "released" if recovered else "not_released",
                expected_fingerprint,
            )
        self._sleep(30)
        self._recover_on_startup()
        self._retry_dead_letter_queue()
        first_cycle = True
        while self._running:
            try:
                if first_cycle:
                    logger.info(
                        "BrandScheduler '%s': startup complete", self.brand.name
                    )
                    first_cycle = False
                else:
                    self._process_queued_automation_jobs()
                    self._process_queued_manual_jobs()
                    self._check_schedule()
                    self._check_scheduled_posts()
                    self._retry_dead_letter_queue()
            except Exception as e:
                logger.error(
                    "BrandScheduler '%s' error: %s", self.brand.id, e
                )
            self._sleep(60)

    def _recover_on_startup(self) -> None:
        if not self._job_service:
            return
        try:
            workspace_id = str(getattr(self.brand, "workspace_id", "") or "").strip()
            if not workspace_id or workspace_id.lower() in {"default", "unbound", "platform"}:
                logger.error("[%s] Refusing startup slot recovery without concrete workspace identity", self.brand.name)
                return
            now_local = datetime.now(self.timezone)
            today = now_local.date()
            hour = now_local.hour
            if hour in self.content_hours:
                idempotency_key = (
                    f"{self.brand.id}-{today.isoformat()}-{hour:02d}-content"
                )
                if not _job_call(
                    self._job_service, "is_slot_claimed", idempotency_key,
                    workspace_id=workspace_id,
                ):
                    if now_local.minute < 30:
                        logger.info(
                            "BrandScheduler '%s': recovering missed slot hour=%d",
                            self.brand.name, hour,
                        )
                        self._trigger_workflow("scheduled", today, hour)
        except Exception as e:
            logger.error(
                "BrandScheduler '%s': startup recovery failed: %s",
                self.brand.name, e,
            )

    def _retry_dead_letter_queue(self) -> None:
        """Retry failed posts from the dead letter queue.

        v4.6 — SLOT TERMINAL SHORT-CIRCUIT:

        Before calling _trigger_workflow on a DLQ entry, check whether
        the entry's slot has already resolved to a terminal state
        (PUBLISHED or FAILED). If so, the retry would either duplicate
        a successful publish (if PUBLISHED) or waste work on a slot that
        has exhausted its retries (if FAILED). In both cases, ack the
        DLQ entry without running the workflow.

        v4.5 — DATE COERCION FIX:
        The DLQ stores entries via JSON (file or Supabase jsonb), so
        `today` round-trips as a string. Coerce it back to a date (and
        `hour` to an int) before passing it to _trigger_workflow, which
        calls `today.isoformat()`.
        """
        route = content_publishing_route()
        if not content_publishing_enabled() or route == "invalid":
            logger.warning(
                "[%s] Dead-letter retries held: publishing is disabled or route is invalid",
                getattr(getattr(self, "brand", None), "name", "unknown"),
            )
            return
        if route == "director" and not director_content_routing_enabled():
            _director_content_route_decision(
                getattr(self, "brand", None),
                entry_point="scheduler.dead_letter_retry",
            )
            return
        retryable = self._dead_letter_queue.pop_retryable(
            limit=3,
            brand_id=str(self.brand.id),
            workspace_id=str(getattr(self.brand, "workspace_id", "") or ""),
        )
        for entry in retryable:
            self._metrics.retry_attempts_total += 1
            logger.info(
                "[%s] Retrying dead letter entry: %s",
                self.brand.name, entry.get("id"),
            )
            try:
                meta = self._dead_letter_queue._extract_meta(entry)
                today_date = _coerce_date(meta.get("today"))
                hour_int = _coerce_int(meta.get("hour"))

                # v4.6 — Slot terminal short-circuit.
                # If the slot has already resolved, ack the DLQ entry
                # without retrying. This prevents re-publishing a
                # PUBLISHED slot and re-failing a terminal-FAILED slot.
                source_kind = str(meta.get("source") or "scheduled").strip().lower()
                manual_job_id = meta.get("automation_job_id")
                if source_kind == "manual":
                    if route == "director":
                        self._dead_letter_queue.resolve(
                            entry,
                            "manual publishing uses the shared Director content route; "
                            "manual jobs are not replayed",
                        )
                        continue
                    if manual_job_id and self._job_service:
                        manual_job = _job_call(
                            self._job_service, "find_by_id", str(manual_job_id)
                        )
                        if not manual_job:
                            archive_lookup = getattr(
                                self._job_service, "find_archived_by_job_id", None
                            )
                            archived = (
                                _job_call(
                                    self._job_service,
                                    "find_archived_by_job_id",
                                    str(manual_job_id),
                                    brand_id=str(self.brand.id),
                                    workspace_id=str(getattr(self.brand, "workspace_id", "") or ""),
                                )
                                if callable(archive_lookup) else None
                            )
                            if archived:
                                self._dead_letter_queue.ack(entry)
                            else:
                                self._dead_letter_queue.reschedule(
                                    entry,
                                    "manual automation job is absent from both the live table and recovery archive",
                                )
                            continue
                        if (
                            str(getattr(manual_job, "brand_id", "")) != str(self.brand.id)
                            or str(getattr(manual_job, "workspace_id", ""))
                            != str(getattr(self.brand, "workspace_id", ""))
                        ):
                            self._dead_letter_queue.resolve(
                                entry, "manual job scope did not match this brand/workspace"
                            )
                            continue
                        manual_status = getattr(
                            getattr(manual_job, "status", None),
                            "value",
                            getattr(manual_job, "status", None),
                        )
                        if manual_status == JobStatus.RETRY_PENDING.value:
                            manual_job = _job_call(
                                self._job_service, "reset_to_pending", manual_job.job_id
                            )
                        elif manual_status != JobStatus.QUEUED.value:
                            if manual_status in {
                                JobStatus.PUBLISHED.value, JobStatus.FAILED.value,
                            }:
                                self._dead_letter_queue.ack(entry)
                            else:
                                self._dead_letter_queue.defer(
                                    entry, f"manual job is currently {manual_status}", delay_seconds=300
                                )
                            continue
                        accepted = bool(manual_job) and self._trigger_workflow(
                            source="dead_letter_retry", existing_job=manual_job,
                        )
                        if accepted:
                            self._dead_letter_queue.ack(entry)
                        else:
                            self._dead_letter_queue.reschedule(
                                entry, "manual DLQ workflow was not accepted"
                            )
                        continue

                if source_kind != "manual" and (
                    today_date is None or hour_int is None
                ):
                    self._dead_letter_queue.resolve(
                        entry,
                        "scheduled DLQ entry is missing its original date/hour slot metadata",
                    )
                    continue

                if today_date is not None and hour_int is not None and self._job_service:
                    # Do not let legacy DLQ entries create a fresh slot before
                    # the normal workflow gate gets a chance to inspect cooldown.
                    try:
                        cooldown_active = _job_call(
                            self._job_service,
                            "has_recent_provider_outage",
                            brand_id=str(self.brand.id),
                            workspace_id=str(getattr(self.brand, "workspace_id", "") or ""),
                            cooldown_seconds=1800,
                        )
                    except Exception as gate_error:
                        logger.error(
                            "[%s] Provider cooldown lookup failed during DLQ recovery; retaining entry without retry: %s",
                            self.brand.name, gate_error,
                        )
                        self._dead_letter_queue.defer(
                            entry, "provider cooldown lookup failed", delay_seconds=300
                        )
                        continue
                    if cooldown_active:
                        self._dead_letter_queue.defer(
                            entry, "provider cooldown is active", delay_seconds=1800
                        )
                        logger.info(
                            "[%s] Deferred DLQ retry during active provider cooldown",
                            self.brand.name,
                        )
                        continue

                    _, slot_signal = self._get_or_create_automation_job(
                        brand_id=self.brand.id,
                        workspace_id=getattr(self.brand, "workspace_id", ""),
                        slot_date=today_date.isoformat(),
                        slot_hour=hour_int,
                        job_id=f"dlq_check_{entry.get('id')}",
                        source="dead_letter_retry",
                    )
                    if slot_signal in {"SLOT_TERMINAL", "SLOT_DELEGATED"}:
                        self._dead_letter_queue.ack(entry)
                        logger.info(
                            "[%s] Dead letter entry %s resolved by %s slot; acked",
                            self.brand.name,
                            entry.get("id"),
                            "Director handoff" if slot_signal == "SLOT_DELEGATED" else "terminal",
                        )
                        continue
                    if slot_signal == "STALE_HELD":
                        self._dead_letter_queue.defer(
                            entry,
                            "stale job evidence incomplete; manual reconciliation required",
                            delay_seconds=6 * 60 * 60,
                        )
                        logger.warning(
                            "[%s] Dead letter entry %s deferred: stale job remains quarantined",
                            self.brand.name, entry.get("id"),
                        )
                        continue

                accepted = self._trigger_workflow(
                    source="dead_letter_retry",
                    today=today_date,
                    hour=hour_int,
                    scheduled_post_id=meta.get("scheduled_post_id"),
                    scheduled_caption=meta.get("scheduled_caption"),
                )
                if accepted:
                    self._dead_letter_queue.ack(entry)
                else:
                    self._dead_letter_queue.reschedule(
                        entry, "scheduled DLQ workflow was not accepted"
                    )
                    logger.warning(
                        "[%s] Dead letter entry %s was not accepted; rescheduled with bounded backoff",
                        self.brand.name, entry.get("id"),
                    )
            except Exception as e:
                logger.error(
                    "[%s] Dead letter retry failed: %s — re-queueing",
                    self.brand.name, e,
                )
                self._dead_letter_queue.reschedule(entry, str(e))

    def _process_queued_automation_jobs(self, limit: int = 50) -> int:
        """Archive abandoned QUEUED scheduled jobs; never replay a workflow.

        A QUEUED scheduled job that never started has no persisted step
        checkpoint, so executing it would replay the pipeline from scratch.
        This consumer therefore applies only the established recovery-archive
        policy: archive and remove a zero-attempt, never-started, aged job when
        no durable dispatch evidence exists, and hold otherwise. Returns the
        number of rows archived.
        """
        if not self._job_service:
            return 0
        workspace_id = str(getattr(self.brand, "workspace_id", "") or "").strip()
        if not workspace_id or workspace_id.lower() in {"default", "unbound", "platform"}:
            logger.error("[%s] Refusing queued-job read without concrete workspace identity", self.brand.name)
            return 0

        try:
            queued_jobs = _job_call(
                self._job_service,
                "find_by_brand",
                self.brand.id,
                JobStatus.QUEUED,
                limit=limit,
                oldest_first=True,
                workspace_id=workspace_id,
            )
        except Exception as exc:
            logger.error(
                "[%s] Could not load queued automation jobs: %s",
                self.brand.name, exc,
            )
            return 0

        now_utc = datetime.now(timezone.utc)

        def _queue_order(job):
            value = (
                getattr(job, "scheduled_for", None)
                or getattr(job, "created_at", None)
                or now_utc
            )
            if not isinstance(value, datetime):
                return now_utc
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return value.astimezone(timezone.utc)

        candidates = sorted(queued_jobs or [], key=_queue_order)
        archived_count = 0

        for job in candidates:
            try:
                raw_status = getattr(job, "status", None)
                status = getattr(raw_status, "value", raw_status)
                raw_workflow_type = getattr(job, "workflow_type", None)
                workflow_type = getattr(raw_workflow_type, "value", raw_workflow_type)
                if status != JobStatus.QUEUED.value:
                    continue
                if getattr(job, "brand_id", None) != self.brand.id:
                    continue
                if str(getattr(job, "workspace_id", "") or "") != workspace_id:
                    logger.warning(
                        "[%s] Skipping queued job %s: workspace scope mismatch",
                        self.brand.name, getattr(job, "job_id", "?"),
                    )
                    continue
                if workflow_type != WorkflowType.CONTENT_PUBLISH.value:
                    continue
                if str(getattr(job, "source", "")) != "scheduled":
                    continue

                scheduled_for = getattr(job, "scheduled_for", None)
                if not isinstance(scheduled_for, datetime):
                    continue
                if scheduled_for.tzinfo is None:
                    scheduled_for = scheduled_for.replace(tzinfo=timezone.utc)
                if scheduled_for > now_utc:
                    continue

                key = str(getattr(job, "idempotency_key", "") or "")
                prefix = f"{self.brand.id}-"
                if not key.startswith(prefix):
                    continue
                try:
                    slot_date_raw, slot_hour_raw, slot_kind = key[len(prefix):].rsplit("-", 2)
                    if slot_kind != "content":
                        continue
                    slot_date = date.fromisoformat(slot_date_raw)
                    slot_hour = int(slot_hour_raw)
                    if slot_hour < 0 or slot_hour > 23:
                        continue
                except (TypeError, ValueError):
                    logger.warning(
                        "[%s] Skipping queued job %s: invalid scheduled-slot key",
                        self.brand.name, getattr(job, "job_id", "?"),
                    )
                    continue

                logger.info(
                    "[%s] Checking overdue queued job %s for slot %s %02d:00 UTC",
                    self.brand.name,
                    getattr(job, "job_id", "?"),
                    slot_date.isoformat(),
                    slot_hour,
                )
                archived = _job_call(
                    self._job_service,
                    "archive_abandoned_unstarted_job",
                    job_id=str(getattr(job, "job_id", "") or ""),
                    brand_id=str(self.brand.id),
                    workspace_id=workspace_id,
                    idempotency_key=key,
                    expected_status=JobStatus.QUEUED,
                )
                if archived:
                    archived_count += 1
                else:
                    logger.warning(
                        "[%s] Queued job %s held for reconciliation; not executed",
                        self.brand.name, getattr(job, "job_id", "?"),
                    )
            except Exception as exc:
                logger.error(
                    "[%s] Queued job cleanup failed for %s: %s",
                    self.brand.name, getattr(job, "job_id", "?"), exc,
                )

        return archived_count

    def _process_queued_manual_jobs(self, limit: int = 25) -> int:
        """Execute persisted manual jobs through the BrandScheduler workflow."""
        if not content_publishing_enabled() or content_publishing_route() == "invalid":
            return 0
        if content_publishing_route() == "director":
            _director_content_route_decision(
                getattr(self, "brand", None),
                entry_point="scheduler.queued_manual_jobs",
            )
            logger.info(
                "[%s] Manual publishing uses the shared Director content route; "
                "queued manual jobs remain held",
                getattr(getattr(self, "brand", None), "name", "unknown"),
            )
            return 0
        if not self._job_service or not self.ai_profile:
            return 0
        workspace_id = str(getattr(self.brand, "workspace_id", "") or "")
        try:
            jobs = _job_call(
                self._job_service, "find_by_brand", self.brand.id,
                JobStatus.QUEUED, limit=limit, oldest_first=True,
                workflow_type=WorkflowType.MANUAL_PUBLISH, source="manual",
                workspace_id=workspace_id,
            )
        except Exception as exc:
            logger.error("[%s] Could not load queued manual jobs: %s", self.brand.name, exc)
            return 0

        processed = 0
        for job in jobs or []:
            status = getattr(getattr(job, "status", None), "value", getattr(job, "status", None))
            workflow_type = getattr(getattr(job, "workflow_type", None), "value", getattr(job, "workflow_type", None))
            if status != JobStatus.QUEUED.value:
                continue
            if workflow_type != WorkflowType.MANUAL_PUBLISH.value or getattr(job, "source", None) != "manual":
                continue
            if getattr(job, "brand_id", None) != self.brand.id:
                continue
            if str(getattr(job, "workspace_id", "") or "") != workspace_id:
                logger.warning("[%s] Skipping manual job %s: workspace scope mismatch", self.brand.name, getattr(job, "job_id", "?"))
                continue
            scheduled_for = getattr(job, "scheduled_for", None)
            if isinstance(scheduled_for, datetime):
                if scheduled_for.tzinfo is None:
                    scheduled_for = scheduled_for.replace(tzinfo=timezone.utc)
                if scheduled_for > datetime.now(timezone.utc):
                    continue
            if self._trigger_workflow(source="manual", existing_job=job):
                processed += 1
        return processed

    def _check_schedule(self) -> None:
        route = content_publishing_route()
        if not content_publishing_enabled() or route == "invalid":
            logger.warning(
                "[%s] Schedule tick held: publishing is disabled or route is invalid",
                self.brand.name,
            )
            return
        if route == "director" and not director_content_routing_enabled():
            _director_content_route_decision(
                self.brand,
                entry_point="scheduler.schedule_tick",
            )
            return
        status = _brand_status_value(self.brand)
        if status != "active" or not self.ai_profile:
            return

        now_local = datetime.now(self.timezone)
        today = now_local.date()
        hour = now_local.hour

        self._fired_slots = {
            (d, h, k) for d, h, k in self._fired_slots if d == today
        }

        if hour in self.content_hours and (today, hour, "content") not in self._fired_slots:
            posts_today = sum(1 for d, h, k in self._fired_slots if k == "content")
            if posts_today < self.max_posts_per_day:
                self._trigger_workflow("scheduled", today, hour)


    def _check_scheduled_posts_brand_scheduler(self) -> None:
        """Claim tenant-scoped scheduled_posts and run the BrandScheduler workflow."""
        if not self._job_service:
            return

        if _brand_status_value(self.brand) != "active":
            _director_content_route_decision(
                self.brand,
                entry_point="scheduler.scheduled_posts",
            )
            return

        if self._supabase_circuit.is_open:
            logger.debug(
                "[%s] Circuit open — skipping scheduled post check",
                self.brand.name,
            )
            return

        workspace_id = concrete_workspace_id(getattr(self.brand, "workspace_id", None))
        brand_id = str(getattr(self.brand, "id", "") or "").strip()
        if not workspace_id or not brand_id:
            logger.error("[%s] Refusing scheduled-post read without concrete brand/workspace identity", self.brand.name)
            return

        try:
            from services.supabase import supabase_service
            if not supabase_service or not supabase_service.client:
                return

            now_utc = datetime.now(timezone.utc)

            try:
                supabase_service.client.rpc("recover_scheduled_post_claims", {
                    "p_limit": 100,
                }).execute()
            except Exception as recovery_exc:
                logger.error(
                    "[%s] Scheduled claim recovery failed: %s",
                    self.brand.name, recovery_exc,
                )

            post_result = retry_with_backoff(
                lambda: supabase_service.client.table("scheduled_posts")
                .select("id,caption,workspace_id,brand_id,scheduled_for")
                .order("scheduled_for")
                .eq("brand_id", brand_id)
                .eq("workspace_id", workspace_id)
                .lte("scheduled_for", now_utc.isoformat())
                .eq("status", "queued")
                .limit(1)
                .execute(),
                max_retries=2,
            )

            if not post_result.data:
                self._supabase_circuit.record_success()
                return

            post_row = post_result.data[0]
            if (
                str(post_row.get("workspace_id") or "") != workspace_id
                or str(post_row.get("brand_id") or "") != brand_id
            ):
                logger.error(
                    "[%s] Refusing scheduled post claim: returned row scope mismatch",
                    self.brand.name,
                )
                return
            post_id = post_row["id"]

            worker_id = getattr(self, "_worker_id", None) or f"scheduler:{self.brand.id}:{id(self)}"
            result = retry_with_backoff(
                lambda: supabase_service.client.rpc("claim_scheduled_post", {
                    "p_id": post_id,
                    "p_worker": worker_id,
                    "p_lease_seconds": 300,
                }).execute(),
                max_retries=2,
            )

            claimed = result.data if hasattr(result, 'data') else []
            if claimed:
                claimed_row = claimed[0] if isinstance(claimed, list) else None
                if (
                    not isinstance(claimed_row, dict)
                    or str(claimed_row.get("workspace_id") or "") != workspace_id
                    or str(claimed_row.get("brand_id") or "") != brand_id
                    or str(claimed_row.get("id") or "") != str(post_id)
                ):
                    logger.error(
                        "[%s] Refusing to execute scheduled post: claimed row scope mismatch",
                        self.brand.name,
                    )
                    return
                self._supabase_circuit.record_success()
                logger.info(
                    "[%s] Scheduled post claimed: id=%s",
                    self.brand.name, post_id,
                )
                slot = _slot_from_scheduled_for(
                    post_row.get("scheduled_for"), self.timezone,
                )
                if slot is None:
                    _director_content_route_decision(
                        self.brand,
                        entry_point="scheduler.scheduled_posts",
                    )
                    logger.error(
                        "[%s] Scheduled post %s has no usable scheduled_for slot; "
                        "holding without publishing",
                        self.brand.name, post_id,
                    )
                    try:
                        supabase_service.client.table("scheduled_posts").update({
                            "status": "queued", "started_at": None,
                            "lease_token": None, "lease_owner": None, "lease_expires_at": None,
                        }).eq("id", post_id).eq("status", "processing").eq("lease_owner", worker_id).execute()
                    except Exception as reset_exc:
                        logger.error(
                            "[%s] Failed to release unschedulable scheduled post %s: %s",
                            self.brand.name, post_id, reset_exc,
                        )
                    return
                stable_suffix = uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"kdo|{workspace_id}|{brand_id}|scheduled-post|{post_id}",
                ).hex[:20]
                source_job_id = f"pub_scheduled_post_{stable_suffix}"
                automation_job = _job_call(
                    self._job_service,
                    "create_scheduled_post_job",
                    brand_id=brand_id,
                    workspace_id=workspace_id,
                    source_record_id=str(post_id),
                    slot_date=slot[0].isoformat(),
                    slot_hour=int(slot[1]),
                    timezone_name=self.timezone_name,
                    job_id=source_job_id,
                    platform=_brand_publish_platform(self.brand),
                )
                if (
                    not automation_job
                    or str(getattr(automation_job, "brand_id", "")) != brand_id
                    or str(getattr(automation_job, "workspace_id", "")) != workspace_id
                    or str(getattr(automation_job, "source", "")) != "scheduled"
                ):
                    logger.error(
                        "[%s] Scheduled post %s has no matching durable automation job; retaining claim",
                        self.brand.name, post_id,
                    )
                    return

                raw_job_status = getattr(automation_job, "status", "")
                job_status = (
                    raw_job_status.value
                    if hasattr(raw_job_status, "value")
                    else str(raw_job_status)
                )
                if job_status == JobStatus.PUBLISHED.value:
                    if not str(getattr(automation_job, "platform_post_id", "") or "").strip():
                        logger.error(
                            "[%s] Scheduled post %s has a PUBLISHED job without provider receipt; retaining claim",
                            self.brand.name, post_id,
                        )
                        return
                    supabase_service.client.table("scheduled_posts").update({
                        "status": "published",
                        "completed_at": datetime.now(timezone.utc).isoformat(),
                    }).eq("id", post_id).eq("status", "processing").eq("lease_owner", worker_id).execute()
                    return
                if job_status not in {
                    JobStatus.CREATED.value,
                    JobStatus.QUEUED.value,
                    JobStatus.RETRY_PENDING.value,
                }:
                    logger.warning(
                        "[%s] Scheduled post %s has existing job status=%s; retaining source claim for reconciliation",
                        self.brand.name, post_id, job_status,
                    )
                    return

                accepted = self._trigger_workflow(
                    "scheduled",
                    today=slot[0],
                    hour=slot[1],
                    scheduled_post_id=post_id,
                    scheduled_caption=post_row.get("caption"),
                    existing_job=automation_job,
                )
                if not accepted:
                    try:
                        latest_job = _job_call(
                            self._job_service,
                            "find_by_id",
                            str(getattr(automation_job, "job_id", source_job_id)),
                        )
                        latest_status = getattr(
                            getattr(latest_job, "status", None),
                            "value",
                            getattr(latest_job, "status", None),
                        )
                        latest_scope_matches = (
                            latest_job is not None
                            and str(getattr(latest_job, "brand_id", "")) == brand_id
                            and str(getattr(latest_job, "workspace_id", "")) == workspace_id
                        )
                        if (
                            latest_scope_matches
                            and latest_status in {
                                JobStatus.CREATED.value,
                                JobStatus.QUEUED.value,
                                JobStatus.RETRY_PENDING.value,
                            }
                        ):
                            supabase_service.client.table("scheduled_posts").update({
                                "status": "queued", "started_at": None,
                                "lease_token": None, "lease_owner": None, "lease_expires_at": None,
                            }).eq("id", post_id).eq("status", "processing").eq("lease_owner", worker_id).execute()
                        else:
                            logger.warning(
                                "[%s] Scheduled post %s remains claimed: workflow state=%s requires reconciliation",
                                self.brand.name, post_id, latest_status,
                            )
                    except Exception as reset_exc:
                        logger.error(
                            "[%s] Failed to reconcile unaccepted scheduled post %s: %s",
                            self.brand.name, post_id, reset_exc,
                        )

        except Exception as e:
            self._supabase_circuit.record_failure()
            logger.error(
                "[%s] Error processing scheduled post: %s",
                self.brand.name, e,
            )


    def _check_scheduled_posts(self) -> None:
        """Dispatch due scheduled_posts through the selected content route."""
        route = content_publishing_route()
        if not content_publishing_enabled() or route == "invalid":
            logger.warning(
                "[%s] Scheduled-post intake held: publishing is disabled or route is invalid",
                getattr(getattr(self, "brand", None), "name", "unknown"),
            )
            return
        if route == "brand_scheduler":
            return self._check_scheduled_posts_brand_scheduler()
        entry_point = "scheduler.scheduled_posts"
        if not director_content_routing_enabled():
            _director_content_route_decision(self.brand, entry_point=entry_point)
            return
        if _brand_status_value(getattr(self, "brand", None)) != "active":
            _director_content_route_decision(self.brand, entry_point=entry_point)
            return

        workspace_id = concrete_workspace_id(
            getattr(getattr(self, "brand", None), "workspace_id", None)
        )
        brand_id = str(getattr(getattr(self, "brand", None), "id", "") or "").strip()
        enabled = str(os.getenv("KDO_DIRECTOR_SCHEDULED_POST_INTAKE_ENABLED", "")).strip().lower() in {
            "1", "true", "yes", "on",
        }
        if not enabled or not workspace_id or not brand_id or self._job_service is None:
            record_content_route_decision(hold_decision(
                reason_code=(
                    "scheduled_post_director_intake_disabled"
                    if not enabled else "scheduled_post_director_job_service_unavailable"
                ),
                detail="Scheduled-post intake remains held until its database migration and durable job service are ready.",
                entry_point=entry_point,
                phase="scheduler",
                workspace_id=workspace_id,
                brand_id=brand_id,
                brand_status=_brand_status_value(getattr(self, "brand", None)),
            ))
            return

        try:
            from services.supabase import supabase_service
            client = supabase_service.service_client or supabase_service.client
            if client is None:
                raise RuntimeError("scheduled_post_supabase_client_unavailable")

            # One bounded workspace/brand RPC also recovers expired leases;
            # the separate claim RPC below remains the concurrency boundary.
            response = client.rpc(
                "list_due_scheduled_posts_for_director",
                {
                    "p_workspace_id": workspace_id,
                    "p_brand_id": brand_id,
                    "p_limit": 5,
                },
            ).execute()
            candidates = getattr(response, "data", None) or []
            for candidate in candidates:
                source_id = str(candidate.get("id") or "").strip()
                if not source_id:
                    continue
                claimed_response = client.rpc(
                    "claim_scheduled_post_for_director",
                    {
                        "p_id": source_id,
                        "p_worker": f"kdo-scheduler:{brand_id}",
                        "p_workspace_id": workspace_id,
                        "p_brand_id": brand_id,
                        "p_lease_seconds": 300,
                    },
                ).execute()
                claimed_rows = getattr(claimed_response, "data", None) or []
                if isinstance(claimed_rows, dict):
                    claimed_rows = [claimed_rows]
                if not claimed_rows:
                    continue
                row = dict(claimed_rows[0])
                lease_token = str(row.get("lease_token") or "").strip()
                scheduled_for = row.get("scheduled_for")
                caption = row.get("caption")
                if not lease_token or not isinstance(caption, str) or not caption.strip() or not scheduled_for:
                    logger.error(
                        "[%s] Claimed scheduled-post row lacks required source identity; leaving lease to expire id=%s",
                        self.brand.name, source_id,
                    )
                    continue

                slot = _slot_from_scheduled_for(scheduled_for, self.timezone)
                if slot is None:
                    logger.error(
                        "[%s] Scheduled-post timestamp cannot be mapped to brand timezone; leaving lease to expire id=%s",
                        self.brand.name, source_id,
                    )
                    continue
                slot_day, slot_hour = slot
                stable_suffix = uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"kdo|{workspace_id}|{brand_id}|scheduled-post|{source_id}",
                ).hex[:20]
                job_id = f"pub_scheduled_post_{stable_suffix}"
                scheduled_for_text = (
                    scheduled_for.isoformat()
                    if isinstance(scheduled_for, datetime)
                    else str(scheduled_for)
                )
                automation_job = _job_call(
                    self._job_service,
                    "create_scheduled_post_job",
                    brand_id=brand_id,
                    workspace_id=workspace_id,
                    source_record_id=source_id,
                    slot_date=slot_day.isoformat(),
                    slot_hour=slot_hour,
                    timezone_name=self.timezone_name,
                    job_id=job_id,
                    platform=_brand_publish_platform(self.brand),
                )
                raw_job_status = getattr(automation_job, "status", "")
                job_status = (
                    raw_job_status.value
                    if hasattr(raw_job_status, "value")
                    else str(raw_job_status)
                )

                from services.director.scheduled_mission_requests import (
                    build_scheduled_mission_request,
                )
                request = build_scheduled_mission_request(
                    workspace_id=workspace_id,
                    brand_id=brand_id,
                    automation_job_id=str(automation_job.id),
                    job_id=str(automation_job.job_id),
                    automation_job_idempotency_key=str(automation_job.idempotency_key),
                    slot_date=slot_day,
                    slot_hour=slot_hour,
                    timezone_name=self.timezone_name,
                    platform=_brand_publish_platform(self.brand),
                    source="scheduled",
                    scheduled_post_id=source_id,
                    scheduled_post_caption=caption,
                    scheduled_post_scheduled_for=scheduled_for_text,
                )
                if job_status not in {JobStatus.CREATED.value, JobStatus.DELEGATED.value}:
                    # A terminal/unknown job must not be retried from scratch.
                    # Persist a durable source-row hold and clear its lease so
                    # the candidate RPC cannot endlessly reclaim this row.
                    hold_response = client.rpc(
                        "record_director_scheduled_mission_intake_hold",
                        {
                            "p_request": request,
                            "p_reason_code": "scheduled_post_automation_job_not_reusable",
                        },
                    ).execute()
                    hold_receipt = getattr(hold_response, "data", None)
                    if isinstance(hold_receipt, list):
                        hold_receipt = hold_receipt[0] if hold_receipt else None
                    if isinstance(hold_receipt, str):
                        try:
                            hold_receipt = json.loads(hold_receipt)
                        except json.JSONDecodeError:
                            hold_receipt = None
                    if not isinstance(hold_receipt, dict) or hold_receipt.get("held") is not True:
                        raise RuntimeError("scheduled_post_terminal_job_hold_not_confirmed")
                    logger.error(
                        "[%s] Scheduled-post source held for reconciliation; job is not reusable id=%s status=%s",
                        self.brand.name, source_id, job_status,
                    )
                    continue

                event_payload = {
                    **request,
                    "_source_claim": {"lease_token": lease_token},
                }
                if not self._emit(
                    "director.scheduled_content_mission.requested",
                    event_payload,
                ):
                    logger.error(
                        "[%s] Scheduled-post Director event was not durably acknowledged; lease will expire id=%s",
                        self.brand.name, source_id,
                    )
                    continue

                if automation_job.status == JobStatus.CREATED:
                    job_result = dict(getattr(automation_job, "result", None) or {})
                    job_result["director_delegation"] = {
                        "status": "received",
                        "request_id": request["request_id"],
                        "correlation_id": request["correlation_id"],
                        "idempotency_key": request["idempotency_key"],
                        "source_record_id": source_id,
                    }
                    automation_job.result = job_result
                    _job_call(
                        self._job_service,
                        "transition",
                        automation_job,
                        JobStatus.DELEGATED,
                    )

                logger.info(
                    "[%s] Scheduled-post row handed to Director request_id=%s source_id=%s",
                    self.brand.name, request["request_id"], source_id,
                )
        except Exception as exc:
            logger.error(
                "[%s] Scheduled-post Director intake failed closed: %s",
                getattr(getattr(self, "brand", None), "name", "unknown"),
                exc,
                exc_info=True,
            )
            record_content_route_decision(hold_decision(
                reason_code="scheduled_post_director_intake_error",
                detail="The scoped claim or durable Director handoff failed; no legacy publish fallback is permitted.",
                entry_point=entry_point,
                phase="scheduler",
                workspace_id=workspace_id,
                brand_id=brand_id,
                brand_status=_brand_status_value(getattr(self, "brand", None)),
            ))
            return

    def _get_or_create_automation_job(
        self, brand_id: str, workspace_id: str, slot_date: str,
        slot_hour: int, job_id: str, source: str = "scheduled",
    ) -> tuple[Optional[AutomationJob], Optional[str]]:
        """Find or create the automation job for a slot.

        Return value:
          (job, idempotency_key)   — proceed with the job
          (None, None)             — skip this slot silently
          (None, "SLOT_TERMINAL")  — slot has already resolved to a
                                     terminal state; caller should ack
                                     any DLQ entry that pointed here
          (None, "CREATED_HELD")   — abandoned CREATED row could not be
                                     archived safely; hold for review
          (None, "QUEUED_HELD")    — QUEUED row is never re-executed here;
                                     the queued-job drain archives it

        v4.6 — TERMINAL SLOT SIGNAL:
          PUBLISHED and FAILED are terminal. Reusing a PUBLISHED job
          would duplicate a successful publish; reusing a FAILED job
          would retry a slot that has exhausted its attempts. Both
          return (None, "SLOT_TERMINAL") so the DLQ retry path can ack
          the entry without executing the workflow.
        """
        if not self._job_service:
            return None, f"{brand_id}-{slot_date}-{slot_hour:02d}-content"

        idempotency_key = f"{brand_id}-{slot_date}-{slot_hour:02d}-content"

        # The failed-job sweep removes terminal rows from automation_jobs but
        # retains their idempotency keys in the recovery archive. Consult that
        # durable record before attempting to recreate a terminal slot.
        archive_lookup = getattr(
            self._job_service, "find_archived_by_idempotency_key", None
        )
        if callable(archive_lookup):
            archived = _job_call(
                self._job_service,
                "find_archived_by_idempotency_key",
                idempotency_key,
                brand_id=str(brand_id),
                workspace_id=str(workspace_id),
            )
            if archived:
                archive_reason = str(
                    archived.get("archive_reason") or "recovery_archive"
                ) if isinstance(archived, dict) else "recovery_archive"
                logger.warning(
                    "[%s] job=%s — slot idempotency key is already archived "
                    "(reason=%s); refusing to create a replacement",
                    self.brand.name, job_id, archive_reason,
                )
                return None, "SLOT_TERMINAL"

        existing = _job_call(
            self._job_service,
            "find_by_idempotency_key",
            idempotency_key,
            brand_id=str(brand_id),
            workspace_id=str(workspace_id),
        )
        if existing:
            if existing.status == JobStatus.RETRY_PENDING:
                logger.info(
                    "[%s] job=%s — reusing RETRY_PENDING job %s",
                    self.brand.name, job_id, existing.id,
                )
                job = _job_call(
                    self._job_service, "reset_to_pending", existing.job_id,
                )
                if job:
                    return job, idempotency_key
                logger.warning(
                    "[%s] job=%s — reset_to_pending returned nothing for job_id=%s "
                    "(status=%s); skipping slot",
                    self.brand.name, job_id, existing.job_id,
                    existing.status.value if hasattr(existing.status, "value") else existing.status,
                )
                return None, None

            if existing.status == JobStatus.QUEUED:
                # A queued scheduled job has no persisted step checkpoint, so
                # running it would replay the workflow from scratch. Hold the
                # slot; the queued-job drain archives it under the recovery
                # archive policy instead of executing it.
                logger.warning(
                    "[%s] job=%s — QUEUED slot held for archive; not executing",
                    self.brand.name, job_id,
                )
                return None, "QUEUED_HELD"

            if existing.status == JobStatus.DELEGATED:
                logger.info(
                    "[%s] job=%s — slot already handed to Director as job %s",
                    self.brand.name, job_id, existing.id,
                )
                return None, "SLOT_DELEGATED"

            if existing.status == JobStatus.CREATED:
                archive_created = getattr(
                    self._job_service,
                    "archive_abandoned_unstarted_job",
                    None,
                )
                if source == "scheduled" and callable(archive_created):
                    archived = _job_call(
                        self._job_service,
                        "archive_abandoned_unstarted_job",
                        job_id=str(getattr(existing, "job_id", "") or ""),
                        brand_id=str(brand_id),
                        workspace_id=str(workspace_id),
                        idempotency_key=idempotency_key,
                        expected_status=JobStatus.CREATED,
                    )
                    if archived:
                        logger.warning(
                            "[%s] job=%s — abandoned CREATED job archived as a "
                            "terminal slot; no workflow executed",
                            self.brand.name, job_id,
                        )
                        return None, "SLOT_TERMINAL"
                logger.warning(
                    "[%s] job=%s — CREATED slot held; no safe terminal proof or archive race lost",
                    self.brand.name, job_id,
                )
                return None, "CREATED_HELD"

            if existing.status == JobStatus.PUBLISHED:
                logger.info(
                    "[%s] job=%s — slot already completed by %s",
                    self.brand.name, job_id, existing.id,
                )
                return None, "SLOT_TERMINAL"

            if existing.status == JobStatus.FAILED:
                logger.info(
                    "[%s] job=%s — slot already failed by %s",
                    self.brand.name, job_id, existing.id,
                )
                return None, "SLOT_TERMINAL"

            if existing.status == JobStatus.STALE and source == "dead_letter_retry":
                recover_stale = getattr(
                    self._job_service,
                    "recover_safe_pre_publish_stale_job",
                    None,
                )
                if callable(recover_stale):
                    recovered_job = _job_call(
                        self._job_service,
                        "recover_safe_pre_publish_stale_job",
                        job_id=str(getattr(existing, "job_id", "") or ""),
                        brand_id=str(brand_id),
                        workspace_id=str(workspace_id),
                        idempotency_key=idempotency_key,
                    )
                    if (
                        recovered_job
                        and getattr(recovered_job, "status", None) == JobStatus.QUEUED
                        and str(getattr(recovered_job, "brand_id", "")) == str(brand_id)
                        and str(getattr(recovered_job, "workspace_id", "")) == str(workspace_id)
                        and str(getattr(recovered_job, "idempotency_key", "")) == idempotency_key
                    ):
                        logger.warning(
                            "[%s] job=%s — evidence-gated pre-publish recovery accepted for original job %s",
                            self.brand.name, job_id, recovered_job.job_id,
                        )
                        return recovered_job, idempotency_key
                logger.warning(
                    "[%s] job=%s — STALE job held; insufficient durable pre-publish evidence or recovery race lost",
                    self.brand.name, job_id,
                )
                return None, "STALE_HELD"

            logger.info(
                "[%s] job=%s — slot already claimed (status=%s) by %s",
                self.brand.name, job_id, existing.status.value, existing.id,
            )
            return None, None

        try:
            automation_job = _job_call(
                self._job_service, "create_scheduled_job",
                brand_id=brand_id, workspace_id=workspace_id,
                slot_date=slot_date, slot_hour=slot_hour, job_id=job_id,
                timezone_name=getattr(self.timezone, "key", "UTC"),
            )
            return automation_job, idempotency_key
        except Exception as e:
            from core.errors import DuplicateJobError
            if isinstance(e, DuplicateJobError):
                return None, None
            raise

    def _build_workflow_context(self, **kwargs) -> dict:
        """Bind every post workflow to its owning brand and concrete workspace."""
        workspace_id = str(getattr(self.brand, "workspace_id", "") or "").strip()
        brand_id = str(getattr(self.brand, "id", "") or "").strip()
        if (
            not workspace_id
            or workspace_id.lower() in {"default", "unbound", "platform"}
            or not brand_id
        ):
            raise ValueError(
                "Post workflow requires a concrete brand and tenant workspace"
            )
        return {
            **kwargs,
            "brand": self.brand,
            "brand_id": brand_id,
            "workspace_id": workspace_id,
        }

    def _build_workflow_checkpoint(
        self,
        *,
        workflow,
        automation_job,
        job_id: str,
        idempotency_key: Optional[str],
        wf_kwargs: dict,
    ):
        """Build an opt-in checkpoint coordinator for this job.

        Checkpointing is intentionally disabled unless the operator enables
        it. When enabled, a failure to construct the durable store is a hold,
        never a silent fallback to step 1.
        """
        enabled = os.getenv(
            "KDO_WORKFLOW_CHECKPOINTS_ENABLED", "false"
        ).strip().lower() in {"1", "true", "yes", "on"}
        if not enabled or automation_job is None:
            return None

        from services.workflow_checkpoint_store import (
            build_workflow_checkpoint_store,
        )
        from workflows.checkpointing import (
            WorkflowCheckpointCoordinator,
            WorkflowCheckpointHold,
        )

        try:
            store = build_workflow_checkpoint_store()
            return WorkflowCheckpointCoordinator(
                store=store,
                workflow_name=getattr(workflow, "name", ""),
                steps=list(getattr(workflow, "steps", []) or []),
                automation_job_id=str(getattr(automation_job, "job_id", "") or job_id),
                automation_job_pk=getattr(automation_job, "id", None),
                workspace_id=str(getattr(self.brand, "workspace_id", "") or ""),
                brand_id=str(getattr(self.brand, "id", "") or ""),
                execution_id=str(wf_kwargs.get("correlation_id") or job_id),
                idempotency_key=idempotency_key,
                prior_attempt_count=int(
                    getattr(automation_job, "attempt_count", 0) or 0
                ),
                resume=bool(int(getattr(automation_job, "attempt_count", 0) or 0)),
            )
        except Exception as exc:
            from core.redaction import sanitize_error_message

            logger.warning(
                "[%s] Workflow checkpoint setup failed: %s",
                self.brand.name,
                sanitize_error_message(exc, max_len=500),
            )
            raise WorkflowCheckpointHold(
                "Workflow checkpointing is enabled but unavailable "
                "(checkpoint_store_unavailable)",
                code="checkpoint_store_unavailable",
            ) from exc

    def _execute_workflow(self, workflow, wf_kwargs: dict, checkpoint=None):
        """Run the workflow with an optional async history store and checkpoint.

        v4.6 — RE-INDENTED: this method body was previously de-dented
        to module scope, which raised IndentationError and prevented
        the module from importing. The `workflow_history` lookup is
        best-effort: if the container lacks `AsyncWorkflowHistory`
        the workflow still executes without it.
        """
        # 1. Resolve the history store from the container
        workflow_history = None
        if self._container is not None:
            try:
                from api.v1_stores import AsyncWorkflowHistory
                workflow_history = self._container.try_resolve(AsyncWorkflowHistory)
            except Exception:
                pass

        # 2. Pass it into the workflow execution
        maybe = workflow.execute_async(
            initial_context=wf_kwargs,
            workflow_history=workflow_history,
            checkpoint=checkpoint,
        )
        return _run_awaitable_sync(maybe)

    def _extract_workflow_outcome(
        self, result, *, context_platform: Optional[str] = None
    ) -> tuple[str, bool, List[str], bool]:
        topic, publish_ok, platforms, queued_publish = "", False, [], False

        for step in result.steps:
            if step.step_name == "select_topic" and step.ok:
                topic = (step.output or {}).get("topic", "")
            elif step.step_name == "publish":
                publish_ok = step.ok
                output = step.output if isinstance(step.output, dict) else {}

                queued_publish = bool(output.get("queued"))

                if not step.ok:
                    continue

                status_str = str(output.get("status") or "").strip().lower()
                is_flat = (
                    "status" in output
                    or isinstance(output.get("ok"), bool)
                    or "post_id" in output
                    or "platform_post_id" in output
                    or "provider_object_id" in output
                )

                if is_flat:
                    ok_flag = bool(output.get("ok")) or status_str in (
                        "ok", "succeeded", "success", "published"
                    )
                    post_id = (
                        output.get("post_id")
                        or output.get("platform_post_id")
                        or output.get("provider_object_id")
                    )
                    if ok_flag and post_id:
                        _platform = (
                            output.get("platform")
                            or context_platform
                            or "facebook"
                        )
                        platforms = [_platform]
                else:
                    platforms = [
                        k for k, v in output.items()
                        if isinstance(v, dict) and v.get("ok")
                    ]

        return topic, publish_ok, platforms, queued_publish

    @staticmethod
    def _extract_publish_receipt(result) -> Optional[dict]:
        """Return provider receipt metadata only for a confirmed publish step."""
        for step in getattr(result, "steps", []) or []:
            if getattr(step, "step_name", None) != "publish" or not getattr(step, "ok", False):
                continue
            output = step.output if isinstance(step.output, dict) else {}
            if output.get("queued"):
                return None

            status = str(output.get("status") or "").strip().lower()
            flat_id = (
                output.get("platform_post_id")
                or output.get("provider_object_id")
                or output.get("post_id")
            )
            flat_ok = bool(output.get("ok")) or status in {
                "ok", "succeeded", "success", "published",
            }
            if flat_ok and flat_id:
                return {
                    "platform_post_id": str(flat_id),
                    "page_id": output.get("page_id"),
                    "account_id": output.get("account_id"),
                    "platform": output.get("platform"),
                }

            for key, value in output.items():
                if not isinstance(value, dict):
                    continue
                nested_status = str(value.get("status") or "").strip().lower()
                nested_ok = bool(value.get("ok")) or nested_status in {
                    "ok", "succeeded", "success", "published",
                }
                nested_id = (
                    value.get("platform_post_id")
                    or value.get("provider_object_id")
                    or value.get("post_id")
                )
                if nested_ok and nested_id:
                    return {
                        "platform_post_id": str(nested_id),
                        "page_id": value.get("page_id") or output.get("page_id"),
                        "account_id": value.get("account_id") or output.get("account_id"),
                        "platform": value.get("platform") or key,
                    }
        return None

    @staticmethod
    def _extract_confirmed_post_id(result) -> Optional[str]:
        """Compatibility wrapper returning only the confirmed provider post ID."""
        receipt = BrandScheduler._extract_publish_receipt(result)
        return receipt.get("platform_post_id") if receipt else None

    def _trigger_workflow(
        self, source: str = "scheduled", today=None, hour=None,
        scheduled_post_id: Optional[str] = None,
        scheduled_caption: Optional[str] = None,
        existing_job: Optional[AutomationJob] = None,
    ) -> bool:
        job_source = str(getattr(existing_job, "source", "") or "").strip().lower()
        resolved_source = str(source or "").strip().lower() or "scheduled"
        route = content_publishing_route()
        director_route = route == "director"
        route_decision = None
        manual_request = resolved_source == "manual" or job_source == "manual"

        if not content_publishing_enabled() or route == "invalid":
            logger.error(
                "[%s] Publishing held before any lock/job/workflow: enabled=%s route=%s",
                getattr(getattr(self, "brand", None), "name", "unknown"),
                content_publishing_enabled(),
                route,
            )
            return False

        if director_route:
            route_decision = _director_content_route_decision(
                getattr(self, "brand", None),
                entry_point=f"scheduler.{resolved_source}",
            )

        brand_id = str(getattr(getattr(self, "brand", None), "id", "") or "").strip()
        workspace_id = concrete_workspace_id(
            getattr(getattr(self, "brand", None), "workspace_id", None)
        )
        if (
            not brand_id
            or not workspace_id
            or _brand_status_value(getattr(self, "brand", None)) != "active"
        ):
            logger.error(
                "[%s] Publishing held: brand/workspace identity is missing or inactive",
                getattr(getattr(self, "brand", None), "name", "unknown"),
            )
            return False

        if director_route and not director_content_routing_enabled():
            logger.error(
                "[%s] Director publishing route is disabled; request held",
                getattr(getattr(self, "brand", None), "name", "unknown"),
            )
            return False

        if director_route and manual_request:
            logger.warning(
                "[%s] Manual post requires the selected Director intake route",
                getattr(getattr(self, "brand", None), "name", "unknown"),
            )
            return False

        if director_route and not route_decision.eligible:
            logger.error(
                "[%s] Director content routing held before workflow start: reason=%s",
                getattr(getattr(self, "brand", None), "name", "unknown"),
                route_decision.reason_code,
            )
            return False

        if (
            not manual_request
            and resolved_source in _SCHEDULED_CONTENT_SOURCES
            and (today is None or hour is None)
        ):
            hold = hold_decision(
                reason_code="scheduled_slot_context_missing",
                detail="Scheduled content requires a concrete slot date/hour before workflow execution.",
                entry_point=f"scheduler.{resolved_source}",
                phase="scheduler",
                workspace_id=workspace_id,
                brand_id=brand_id,
                brand_status=_brand_status_value(getattr(self, "brand", None)),
            )
            record_content_route_decision(hold)
            logger.error(
                "[%s] Scheduled content held: no slot date/hour",
                getattr(getattr(self, "brand", None), "name", "unknown"),
            )
            return False

        job_id = str(getattr(existing_job, "job_id", "") or f"pub_{datetime.now().strftime('%Y%m%d')}_{uuid.uuid4().hex[:8]}")
        agent_name = self.ai_profile.name if self.ai_profile else "Gemini"

        # Publishing is an external side effect: local-only locks are never sufficient.
        require_dist = True
        if not self._distributed_lock.acquire(require_distributed=require_dist):
            logger.warning(
                "[%s] Could not acquire publish lock (mode=%s) — skip",
                self.brand.name,
                getattr(self._distributed_lock, "mode", "?"),
            )
            return False
        if getattr(self._distributed_lock, "is_degraded_local", False):
            logger.warning(
                "[%s] Publish lock is DEGRADED_LOCAL — not safe across instances",
                self.brand.name,
            )

        if not self._publish_semaphore.acquire(blocking=False):
            logger.warning(
                "[%s] Backpressure limit reached (%d concurrent) — deferring",
                self.brand.name, self.MAX_CONCURRENT_PUBLISHES,
            )
            self._distributed_lock.release()
            return False

        publish_started = time.monotonic()
        automation_job: Optional[AutomationJob] = existing_job
        idempotency_key: Optional[str] = getattr(existing_job, "idempotency_key", None)
        publish_resources_released = False

        def _release_publish_resources() -> None:
            """Release this pipeline's local slot and owner-token lock once."""
            nonlocal publish_resources_released
            if publish_resources_released:
                return
            publish_resources_released = True
            self._publish_semaphore.release()
            self._distributed_lock.release()

        try:
            if not self._job_service:
                raise RuntimeError(
                    "Publishing requires durable JobService persistence; refusing to run"
                )
            if today is not None and hour is not None:
                workspace_id = getattr(self.brand, "workspace_id", "")
                slot_date = today.isoformat()

                # A prior, explicitly classified provider outage opens a durable
                # brand/workspace cooldown. Check before claiming/creating a slot.
                if source in {"scheduled", "queued_retry", "dead_letter_retry"}:
                    try:
                        provider_cooldown = _job_call(
                            self._job_service,
                            "has_recent_provider_outage",
                            brand_id=str(self.brand.id),
                            workspace_id=str(workspace_id),
                            cooldown_seconds=1800,
                        )
                    except Exception as gate_error:
                        logger.error(
                            "[%s] Provider cooldown lookup failed; failing closed before job creation: %s",
                            self.brand.name, gate_error,
                        )
                        return False
                    if provider_cooldown:
                        logger.warning(
                            "[%s] AI provider cooldown active; scheduled attempt suppressed before job creation",
                            self.brand.name,
                        )
                        return False

                if self._job_service:
                    if existing_job is not None:
                        # A scheduled_posts row already has its own durable,
                        # source-record idempotency key. Reuse that exact job;
                        # do not create a second slot-level job for the same post.
                        if (
                            str(getattr(existing_job, "brand_id", "")) != str(self.brand.id)
                            or str(getattr(existing_job, "workspace_id", "")) != str(workspace_id)
                            or str(getattr(existing_job, "source", "")) != "scheduled"
                            or getattr(existing_job, "workflow_type", None) != WorkflowType.CONTENT_PUBLISH
                        ):
                            logger.error(
                                "[%s] Refusing scheduled-post job with mismatched identity/scope",
                                self.brand.name,
                            )
                            return False
                        existing_status = getattr(
                            getattr(existing_job, "status", None),
                            "value",
                            getattr(existing_job, "status", None),
                        )
                        if existing_status == JobStatus.RETRY_PENDING.value:
                            existing_job = _job_call(
                                self._job_service,
                                "reset_to_pending",
                                str(getattr(existing_job, "job_id", "")),
                            )
                            existing_status = getattr(
                                getattr(existing_job, "status", None),
                                "value",
                                getattr(existing_job, "status", None),
                            )
                        if existing_status not in {
                            JobStatus.CREATED.value,
                            JobStatus.QUEUED.value,
                        }:
                            logger.warning(
                                "[%s] Scheduled-post job %s is %s; refusing a second execution",
                                self.brand.name,
                                getattr(existing_job, "job_id", job_id),
                                existing_status,
                            )
                            return False
                        automation_job = existing_job
                        idempotency_key = str(getattr(existing_job, "idempotency_key", "") or "")
                        if not idempotency_key:
                            logger.error(
                                "[%s] Scheduled-post job has no idempotency key; holding",
                                self.brand.name,
                            )
                            return False
                    else:
                        automation_job, idempotency_key = self._get_or_create_automation_job(
                            brand_id=self.brand.id, workspace_id=workspace_id,
                            slot_date=slot_date, slot_hour=hour, job_id=job_id, source=source,
                        )
                        if automation_job is None and idempotency_key is None:
                            return False
                        if automation_job is None and idempotency_key in {
                            "SLOT_TERMINAL", "SLOT_DELEGATED", "STALE_HELD", "CREATED_HELD",
                            "QUEUED_HELD",
                        }:
                            return False
                    if (
                        director_route
                        and resolved_source in _SCHEDULED_CONTENT_SOURCES
                        and today is not None
                        and hour is not None
                    ):
                        if automation_job is None or not idempotency_key:
                            logger.error(
                                "[%s] Cannot delegate scheduled slot without its durable automation job",
                                self.brand.name,
                            )
                            return False
                        try:
                            from services.director.scheduled_mission_requests import (
                                build_scheduled_mission_request,
                            )
                            request = build_scheduled_mission_request(
                                workspace_id=str(getattr(self.brand, "workspace_id", "") or ""),
                                brand_id=str(getattr(self.brand, "id", "") or ""),
                                automation_job_id=str(getattr(automation_job, "id", "") or ""),
                                job_id=str(getattr(automation_job, "job_id", "") or job_id),
                                automation_job_idempotency_key=str(idempotency_key),
                                slot_date=today,
                                slot_hour=int(hour),
                                timezone_name=self.timezone_name,
                                platform=_brand_publish_platform(self.brand),
                                source=source,
                            )
                        except Exception as request_error:
                            logger.error(
                                "[%s] Scheduled Director request rejected before dispatch: %s",
                                self.brand.name, request_error,
                            )
                            return False

                        # This event is durably persisted before the scheduler
                        # acknowledges the slot. It records a request only; it
                        # does not create a mission, run agents, or publish.
                        if not self._emit(
                            "director.scheduled_content_mission.requested", request
                        ):
                            logger.error(
                                "[%s] Scheduled Director request was not durably acknowledged; slot remains retryable",
                                self.brand.name,
                            )
                            return False

                        # The durable event is the handoff receipt. Move the
                        # source job out of QUEUED only after that receipt exists,
                        # so the one-minute queue sweeper cannot emit it forever.
                        # The inbox's workspace/idempotency uniqueness remains the
                        # retry/crash-window defence if this state write fails.
                        try:
                            job_result = dict(getattr(automation_job, "result", None) or {})
                            job_result["director_delegation"] = {
                                "status": "received",
                                "request_id": request["request_id"],
                                "correlation_id": request["correlation_id"],
                                "idempotency_key": request["idempotency_key"],
                            }
                            automation_job.result = job_result
                            automation_job = _job_call(
                                self._job_service,
                                "transition",
                                automation_job,
                                JobStatus.DELEGATED,
                            )
                        except Exception as transition_error:
                            logger.error(
                                "[%s] Director request %s was persisted but job handoff state could not be saved: %s",
                                self.brand.name,
                                request["request_id"],
                                transition_error,
                            )
                            return False

                        self._fired_slots.add((today, hour, "content"))
                        self._pipeline_status = {
                            "status": "request_pending",
                            "current_step": "durable_director_event_persisted",
                            "progress": 5,
                            "topic": "",
                            "platforms": [],
                            "job_id": job_id,
                            "request_id": request["request_id"],
                        }
                        logger.info(
                            "[%s] Scheduled Director request event persisted request_id=%s job=%s",
                            self.brand.name, request["request_id"], job_id,
                        )
                        _release_publish_resources()
                        return True

                    if automation_job:
                        try:
                            automation_job = _job_call(
                                self._job_service, "transition",
                                automation_job, JobStatus.RUNNING,
                            )
                        except Exception as e:
                            logger.error(
                                "[%s] job=%s — transition to RUNNING failed; refusing workflow execution: %s",
                                self.brand.name, job_id, e,
                            )
                            return False
            elif automation_job is not None:
                if str(getattr(automation_job, "brand_id", "")) != str(self.brand.id) or str(getattr(automation_job, "workspace_id", "")) != str(getattr(self.brand, "workspace_id", "")):
                    logger.error("[%s] Refusing manual job with mismatched brand/workspace scope", self.brand.name)
                    return False
                if getattr(automation_job, "status", None) != JobStatus.QUEUED:
                    return False
                try:
                    automation_job = _job_call(
                        self._job_service, "transition", automation_job, JobStatus.RUNNING,
                    )
                except Exception as e:
                    logger.error("[%s] job=%s — manual job claim failed: %s", self.brand.name, job_id, e)
                    return False

            # Director mode does not execute provider workflows here.
            # BrandScheduler mode intentionally continues into the existing
            # PostPublishWorkflow -> Action Kernel path.
            if director_route:
                logger.error(
                    "[%s] job=%s — Director intake did not accept this direct execution path",
                    self.brand.name, job_id,
                )
                if (
                    automation_job is not None
                    and getattr(automation_job, "status", None) == JobStatus.RUNNING
                ):
                    try:
                        _job_call(
                            self._job_service,
                            "hold_for_reconciliation",
                            automation_job,
                            error="Director route did not durably accept this content request",
                            error_code="DIRECTOR_INTAKE_NOT_ACCEPTED",
                        )
                    except Exception as fence_error:
                        logger.error(
                            "[%s] job=%s — failed to record Director route hold: %s",
                            self.brand.name, job_id, fence_error,
                        )
                _release_publish_resources()
                return False

            logger.info(
                "[%s] job=%s START | brand=%s | source=%s | agent=%s",
                self.brand.name, job_id, self.brand.name, source, agent_name,
            )

            self._emit("scheduler.workflow_started", {
                "brand_id": self.brand.id, "job_id": job_id, "source": source,
            })

            self._emit_dashboard("mission_status", {
                "goal": f"Publish {self.brand.name} Content",
                "stage": "AI Generation", "progress": 5,
                "active_agent": agent_name, "is_active": True,
                "brand_id": self.brand.id, "job_id": job_id,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            })

            self._pipeline_status = {
                "status": "running", "current_step": "ai", "progress": 30,
                "topic": "", "platforms": [], "job_id": job_id,
            }

            content_platform = _brand_publish_platform(self.brand)
            factory_name = (
                "ArticlePublishWorkflowFactory"
                if content_platform == "website"
                else "PostPublishWorkflowFactory"
            )
            workflow_factory = self._container.resolve(factory_name)
            workflow = workflow_factory(
                brand=self.brand, ai_profile=self.ai_profile
            )

            wf_kwargs = self._build_workflow_context(
                job_id=job_id,
                platform=content_platform,
                source=source,
                risk_level="low",
                scheduled_post_id=scheduled_post_id,
                scheduled_caption=scheduled_caption,
            )
            # The PublishStep validates ownership immediately before the
            # external side effect. The automation-job idempotency key is also
            # carried to the governed publish boundary for duplicate protection.
            wf_kwargs["publish_lock"] = self._distributed_lock
            wf_kwargs["publish_idempotency_key"] = idempotency_key
            # Release the brand-scoped lease immediately after a confirmed
            # provider receipt, before non-critical history/event work.
            wf_kwargs["_release_publish_lock"] = _release_publish_resources

            async def _mark_job_published_early(post_id: str, publish_result: dict) -> None:
                nonlocal automation_job
                if automation_job and self._job_service:
                    automation_job = await self._job_service.mark_published(
                        automation_job,
                        post_id=post_id,
                        result=publish_result,
                    )

            wf_kwargs["_mark_job_published_early"] = _mark_job_published_early

            checkpoint = self._build_workflow_checkpoint(
                workflow=workflow,
                automation_job=automation_job,
                job_id=job_id,
                idempotency_key=idempotency_key,
                wf_kwargs=wf_kwargs,
            )
            result = self._execute_workflow(workflow, wf_kwargs, checkpoint=checkpoint)

            # The provider-facing workflow has returned: no external publish
            # operation remains inside this scheduler critical section. Release
            # the global lock before durable state transitions and event delivery,
            # which may be slow or unavailable. A confirmed provider receipt is
            # still persisted below, and uncertain outcomes remain reconciliation-
            # protected rather than being blindly retried.
            _release_publish_resources()

            context_platform = (
                wf_kwargs.get("platform")
                or getattr(self.brand, "platform", "facebook")
            )
            topic, publish_ok, platforms, queued_publish = self._extract_workflow_outcome(
                result, context_platform=context_platform,
            )
            publish_receipt = self._extract_publish_receipt(result)
            confirmed_post_id = (
                publish_receipt.get("platform_post_id")
                if publish_receipt else None
            )

            duration_ms = (time.monotonic() - publish_started) * 1000

            if publish_ok and not queued_publish and not confirmed_post_id:
                logger.error(
                    "[%s] job=%s — publish step returned without a confirmed provider post ID; "
                    "automatic retry suppressed pending reconciliation",
                    self.brand.name, job_id,
                )
                if automation_job and self._job_service:
                    try:
                        _job_call(
                            self._job_service, "mark_failed",
                            automation_job,
                            error="Provider publish outcome unconfirmed; reconcile before retry",
                            error_code="PUBLISH_UNCONFIRMED",
                            retryable=False,
                        )
                    except Exception as persist_error:
                        logger.error(
                            "[%s] job=%s — could not persist unconfirmed publish state: %s",
                            self.brand.name, job_id, persist_error,
                        )
                self._pipeline_status = {
                    "status": "unknown", "current_step": "reconciliation",
                    "progress": 90, "topic": topic, "platforms": [],
                    "job_id": job_id,
                }
                return False

            if publish_ok and not queued_publish and confirmed_post_id:
                if today is not None and hour is not None:
                    self._fired_slots.add((today, hour, "content"))

                if automation_job and self._job_service:
                    try:
                        _job_call(
                            self._job_service, "mark_published",
                            automation_job,
                            post_id=confirmed_post_id,
                            social_account_id=(
                                publish_receipt.get("account_id")
                                if publish_receipt else None
                            ),
                            result={
                                "topic": topic,
                                "platforms": platforms,
                                "receipt": publish_receipt,
                            },
                        )
                    except Exception as e:
                        logger.error(
                            "[%s] job=%s — verified Facebook receipt could not be persisted: %s",
                            self.brand.name, job_id, e,
                        )
                        self._pipeline_status = {
                            "status": "unknown", "current_step": "reconciliation",
                            "progress": 90, "topic": topic, "platforms": [],
                            "job_id": job_id,
                        }
                        return False

                if scheduled_post_id:
                    try:
                        from services.supabase import supabase_service
                        if supabase_service and supabase_service.client:
                            supabase_service.client.table("scheduled_posts").update({
                                "status": "published",
                                "completed_at": datetime.now(timezone.utc).isoformat(),
                            }).eq("id", scheduled_post_id).execute()
                    except Exception as e:
                        logger.error(
                            "[%s] job=%s — scheduled_post update failed: %s",
                            self.brand.name, job_id, e,
                        )

                # The provider receipt and durable job state are now recorded.
                # Do not let dashboard/webhook delivery hold every other brand
                # behind the global publishing mutex.
                _release_publish_resources()

                self._posts_published += 1
                self._metrics.record_publish_success(duration_ms)
                self._pipeline_status = {
                    "status": "idle", "current_step": "", "progress": 100,
                    "topic": topic, "platforms": platforms, "job_id": job_id,
                }
                self._emit("scheduler.workflow_completed", {
                    "brand_id": self.brand.id, "job_id": job_id,
                    "topic": topic, "platforms": platforms,
                    "duration_ms": round(duration_ms),
                })
                self._emit_dashboard("mission_status", {
                    "goal": f"Publish {self.brand.name} Content",
                    "stage": "Complete", "progress": 100,
                    "active_agent": agent_name, "is_active": False,
                    "brand_id": self.brand.id, "job_id": job_id,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                })
                self._notify_webhooks("post_published", {
                    "brand_id": self.brand.id,
                    "job_id": job_id,
                    "topic": topic,
                    "platforms": platforms,
                })
                logger.info(
                    "[%s] job=%s COMPLETED — topic='%s' | platforms=%s | %dms",
                    self.brand.name, job_id, topic, platforms, round(duration_ms),
                )
                return True

            elif queued_publish:
                if scheduled_post_id:
                    try:
                        from services.supabase import supabase_service
                        if supabase_service and supabase_service.client:
                            outbox_id = next(
                                (s.output or {}).get("outbox_id")
                                for s in result.steps
                                if s.step_name == "publish"
                                and isinstance(s.output, dict)
                                and (s.output or {}).get("outbox_id")
                            )
                            supabase_service.client.table("scheduled_posts").update({
                                "status": "outbox_pending",
                                "started_at": datetime.now(timezone.utc).isoformat(),
                                "outbox_id": outbox_id,
                            }).eq("id", scheduled_post_id).eq("status", "processing").execute()
                    except Exception as e:
                        logger.error(
                            "[%s] job=%s — scheduled outbox link failed: %s",
                            self.brand.name, job_id, e,
                        )
                if automation_job and self._job_service:
                    pass
                self._pipeline_status = {
                    "status": "queued", "current_step": "outbox", "progress": 90,
                    "topic": topic, "platforms": [], "job_id": job_id,
                }
                # Durable outbox handoff completes this scheduler's work; the
                # outbox worker owns subsequent provider delivery/reconciliation.
                _release_publish_resources()
                self._emit("scheduler.workflow_queued", {
                    "brand_id": self.brand.id, "job_id": job_id, "topic": topic,
                })
                return True

            else:
                failed = [s.step_name for s in result.steps if not s.ok]
                failure_evidence = result.failure_evidence()
                provider_outage = _is_ai_provider_outage(failure_evidence)
                retryable = _workflow_failure_is_retryable(failure_evidence)
                failure_code = "AI_PROVIDER_UNAVAILABLE" if provider_outage else "WORKFLOW_FAILED"
                # Provider outages are durable terminal evidence, not DLQ work.
                if automation_job and self._job_service:
                    try:
                        automation_job.result = failure_evidence
                        _job_call(
                            self._job_service, "mark_failed",
                            automation_job, error=f"Steps failed: {failed}",
                            error_code=failure_code, retryable=retryable,
                        )
                    except Exception as e:
                        logger.error(
                            "[%s] job=%s — mark failed failed: %s",
                            self.brand.name, job_id, e,
                        )
                self._posts_failed += 1
                self._metrics.record_publish_failure(duration_ms)

                if retryable and source != "dead_letter_retry":
                    self._dead_letter_queue.push(
                        brand_id=self.brand.id,
                        error=f"Steps failed: {failed}",
                        payload={
                            "source": source, "today": today, "hour": hour,
                            "automation_job_id": getattr(automation_job, "job_id", None),
                            "failure_evidence": failure_evidence,
                        },
                        workspace_id=getattr(self.brand, "workspace_id", None),
                    )

                # Failure state and any retry handoff have been persisted.
                # Release before nonessential logging/return-path work.
                _release_publish_resources()
                retry_note = ("provider cooldown opened; retry suppressed" if provider_outage else ("queued for retry" if retryable else "terminal validation failure; retry suppressed"))
                logger.warning(
                    "[%s] job=%s FAILED — steps=%s evidence=%s (%s)",
                    self.brand.name,
                    job_id,
                    failed,
                    [
                        {
                            "step": item["step"],
                            "code": item["error_code"],
                            "reason": item["error"][:300],
                        }
                        for item in failure_evidence["failed_steps"]
                    ],
                    retry_note,
                )
                return False

        except Exception as e:
            from workflows.checkpointing import WorkflowCheckpointHold

            if isinstance(e, WorkflowCheckpointHold):
                duration_ms = (time.monotonic() - publish_started) * 1000
                hold_reason = getattr(e, "reason", str(e))
                hold_code = getattr(e, "code", "workflow_checkpoint_hold")
                if automation_job and self._job_service:
                    try:
                        _job_call(
                            self._job_service,
                            "hold_for_reconciliation",
                            automation_job,
                            error=hold_reason,
                            error_code="CHECKPOINT_HOLD",
                        )
                    except Exception as hold_error:
                        logger.error(
                            "[%s] job=%s — could not persist checkpoint hold: %s",
                            self.brand.name, job_id, hold_error,
                        )
                self._posts_failed += 1
                self._metrics.record_publish_failure(duration_ms)
                self._pipeline_status = {
                    "status": "held", "current_step": "checkpoint_reconciliation",
                    "progress": 0, "topic": "", "platforms": [], "job_id": job_id,
                }
                logger.error(
                    "[%s] job=%s CHECKPOINT HOLD — code=%s reason=%s",
                    self.brand.name, job_id, hold_code, hold_reason,
                )
                _release_publish_resources()
                return False

            duration_ms = (time.monotonic() - publish_started) * 1000
            provider_outage = _is_ai_provider_outage({
                "failed_steps": [{"step": "ai_generation", "error": str(e)}],
            })
            if automation_job and self._job_service:
                try:
                    from core.errors import is_retryable
                    _job_call(
                        self._job_service, "mark_failed",
                        automation_job, error=str(e),
                        error_code="AI_PROVIDER_UNAVAILABLE" if provider_outage else "WORKFLOW_EXCEPTION",
                        retryable=False if provider_outage else is_retryable(e),
                    )
                except Exception:
                    pass
            self._posts_failed += 1
            self._metrics.record_publish_failure(duration_ms)

            if not provider_outage and source != "dead_letter_retry":
                self._dead_letter_queue.push(
                    brand_id=self.brand.id,
                    error=str(e),
                    payload={
                        "source": source, "today": today, "hour": hour,
                        "automation_job_id": getattr(automation_job, "job_id", None),
                    },
                    workspace_id=getattr(self.brand, "workspace_id", None),
                )

            logger.error(
                "[%s] job=%s EXCEPTION: %s (%s)",
                self.brand.name, job_id, e,
                "provider cooldown opened; retry suppressed" if provider_outage else "queued for retry",
            )
            return False
        finally:
            # Covers early returns and exceptions; safe after an earlier
            # terminal-boundary release because the helper is idempotent.
            _release_publish_resources()


    def trigger_manual(self, idempotency_key: Optional[str] = None) -> dict:
        """Create one durable manual job for the BrandScheduler workflow."""
        route = content_publishing_route()
        if not content_publishing_enabled() or route == "invalid":
            return {
                "ok": False,
                "error": "Content publishing is disabled or its route is invalid",
                "reason_code": "content_publishing_disabled",
                "brand": getattr(getattr(self, "brand", None), "name", ""),
            }
        if route == "director":
            _director_content_route_decision(
                getattr(self, "brand", None),
                entry_point="scheduler.manual_job_intake",
            )
            if not director_content_routing_enabled():
                return {
                    "ok": False,
                    "error": "Director content routing is disabled",
                    "reason_code": "director_content_routing_disabled",
                    "brand": getattr(getattr(self, "brand", None), "name", ""),
                }
            return {
                "ok": False,
                "error": "Manual content must enter through the configured Director mission intake",
                "reason_code": "manual_requires_director_intake",
                "brand": getattr(getattr(self, "brand", None), "name", ""),
            }
        if not self._job_service:
            return {
                "ok": False,
                "error": "Manual publishing requires durable JobService persistence",
                "reason_code": "manual_job_service_unavailable",
            }
        if not self.ai_profile:
            return {
                "ok": False,
                "error": "Brand has no AI profile",
                "reason_code": "manual_ai_profile_unavailable",
            }
        workspace_id = concrete_workspace_id(
            getattr(getattr(self, "brand", None), "workspace_id", None)
        )
        brand_id = str(getattr(getattr(self, "brand", None), "id", "") or "").strip()
        if not workspace_id or not brand_id or _brand_status_value(self.brand) != "active":
            return {
                "ok": False,
                "error": "Manual publishing requires an active workspace-owned brand",
                "reason_code": "manual_brand_scope_invalid",
            }

        job_id = f"pub_{datetime.now(timezone.utc).strftime('%Y%m%d')}_{uuid.uuid4().hex[:12]}"
        try:
            automation_job = _job_call(
                self._job_service,
                "create_manual_job",
                brand_id=brand_id,
                workspace_id=workspace_id,
                job_id=job_id,
                platform=_brand_publish_platform(self.brand),
                idempotency_key=idempotency_key or uuid.uuid4().hex,
            )
            if not automation_job:
                raise RuntimeError("Manual publishing job was not durably created")
            raw_status = getattr(automation_job, "status", "")
            status = raw_status.value if hasattr(raw_status, "value") else str(raw_status)
            if status == JobStatus.RETRY_PENDING.value:
                automation_job = _job_call(
                    self._job_service,
                    "reset_to_pending",
                    str(getattr(automation_job, "job_id", job_id)),
                )
                raw_status = getattr(automation_job, "status", "")
                status = raw_status.value if hasattr(raw_status, "value") else str(raw_status)
            accepted_statuses = {
                JobStatus.CREATED.value,
                JobStatus.QUEUED.value,
                JobStatus.RUNNING.value,
                JobStatus.GENERATING.value,
                JobStatus.VALIDATING.value,
                JobStatus.RENDERING.value,
                JobStatus.READY.value,
                JobStatus.PUBLISHING.value,
                JobStatus.DELEGATED.value,
                JobStatus.PUBLISHED.value,
            }
            return {
                "ok": status in accepted_statuses,
                "queued": status in {JobStatus.CREATED.value, JobStatus.QUEUED.value},
                "published": status == JobStatus.PUBLISHED.value,
                "status": status,
                "brand": getattr(self.brand, "name", ""),
                "brand_id": brand_id,
                "workspace_id": workspace_id,
                "job_id": getattr(automation_job, "job_id", job_id),
            }
        except Exception as exc:
            logger.exception("[%s] Failed to enqueue manual publish", self.brand.name)
            return {
                "ok": False,
                "error": str(exc),
                "reason_code": "manual_job_creation_failed",
                "brand": self.brand.name,
            }

    def get_status(self) -> dict:
        today = datetime.now(self.timezone).date()
        posts_today = sum(1 for d, h, k in self._fired_slots if d == today and k == "content")
        job_stats = {}
        if self._job_service:
            try:
                job_stats = _job_call(
                    self._job_service, "get_today_stats", brand_id=self.brand.id,
                )
                posts_today = job_stats.get("published", posts_today)
            except Exception:
                pass
        return {
            "brand_id": self.brand.id,
            "brand_name": self.brand.name,
            "running": self._running,
            "timezone": self.timezone_name,
            "posts_today": posts_today,
            "max_posts_per_day": self.max_posts_per_day,
            "content_hours": self.content_hours,
            "publish_busy": self._publish_lock.locked(),
            "job_stats": job_stats,
            "posts_published": self._posts_published,
            "posts_failed": self._posts_failed,
            "circuit_breaker": self._supabase_circuit.state,
            "dead_letter_count": self._dead_letter_queue.get_count(),
            "success_rate_5m": self._metrics.get_success_rate(300),
            "p95_latency_ms": round(self._metrics.get_p95_latency(), 2),
            **self._pipeline_status,
        }


# ═══════════════════════════════════════════════════════════════════════════
# BRAND SCHEDULER MANAGER v4.0
# ═══════════════════════════════════════════════════════════════════════════


class BrandSchedulerManager:
    def __init__(
        self,
        brand_repository: BrandRepository,
        ai_profile_repository: AIProfileRepository,
    ) -> None:
        self.brand_repo = brand_repository
        self.ai_repo = ai_profile_repository
        self._schedulers: Dict[str, BrandScheduler] = {}
        self._running = False
        self._manager_thread = None
        self._container = None
        self._job_service = None
        self._event_bus = None
        self._event_loop = None
        self._sync_count = 0
        self._supabase_client = None
        self._redis_client = None
        self._workspace_repo = None

    def set_container(self, container: "ServiceContainer") -> None:
        self._container = container
        try:
            from services.job_service import JobService
            self._job_service = container.try_resolve(JobService)
        except Exception:
            pass
        try:
            from core.event_bus import EventBus
            self._event_bus = container.try_resolve(EventBus)
        except Exception:
            pass
        try:
            from services.supabase import get_service_client_from_settings
            self._supabase_client = get_service_client_from_settings()
        except Exception:
            pass
        try:
            from core.redis_client import UpstashRedisClient
            self._redis_client = container.try_resolve(UpstashRedisClient)
        except Exception:
            pass
        try:
            from repositories.workspace_repository import WorkspaceRepository
            self._workspace_repo = container.try_resolve(WorkspaceRepository)
        except Exception:
            pass

        # Refresh dependencies on schedulers created before this container bind.
        # Manual API triggers must share the same durable JobService and Redis lock client.
        for scheduler in self._schedulers.values():
            # A transient/missing container registration must not erase a
            # previously valid dependency from an already-running scheduler.
            # Missing dependencies still fail closed for newly created schedulers
            # and manual triggers.
            if self._job_service is not None:
                scheduler._job_service = self._job_service
            if self._redis_client is not None:
                scheduler._distributed_lock.redis = self._redis_client

    def set_event_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._event_loop = loop
        for scheduler in self._schedulers.values():
            scheduler._event_loop = loop

    async def start(self) -> None:
        if self._running:
            return
        if not self._container:
            logger.error("BrandSchedulerManager: container not set")
            return
        if legacy_brand_allowlist_configured():
            logger.warning(
                "scheduler.director_rollout brand allowlist env is retired and ignored; "
                "eligibility is workspace-scoped active brand discovery"
            )
        self._running = True
        await self._recover_all_stale_jobs()
        await self._sync_brands()
        self._manager_thread = threading.Thread(
            target=self._sync_loop, daemon=True, name="scheduler-manager",
        )
        self._manager_thread.start()
        logger.info("BrandSchedulerManager v4.0: started")

    def stop(self) -> None:
        self._running = False
        for s in self._schedulers.values():
            s.stop()
        if self._manager_thread and self._manager_thread.is_alive():
            self._manager_thread.join(timeout=5)

    async def _recover_all_stale_jobs(self) -> None:
        if not self._job_service:
            return
        try:
            stale_count = 0
            if hasattr(self._job_service, "recover_and_retry"):
                stale_count = await self._job_service.recover_and_retry(
                    stale_minutes=15
                )
            elif hasattr(self._job_service, "recover_stale_jobs"):
                stale_count = await self._job_service.recover_stale_jobs(
                    stale_minutes=15
                )
            if int(stale_count or 0) > 0:
                logger.warning("Recovered %d stale jobs", stale_count)
        except Exception as e:
            logger.error("Stale job recovery failed: %s", e)

    def _resolve_workspace_ids(self) -> list[str]:
        """Enumerate concrete tenant roots without a global brand-row read."""
        return resolve_workspace_ids(self.brand_repo, self._workspace_repo)

    async def _sync_brands(self) -> None:
        loop = asyncio.get_running_loop()
        workspace_ids = await loop.run_in_executor(
            None, self._resolve_workspace_ids,
        )
        if not workspace_ids:
            logger.error(
                "scheduler.sync no concrete workspace identity available; "
                "refusing global brand discovery"
            )
            return
        try:
            brands, active_ids = await loop.run_in_executor(
                None,
                lambda: discover_workspace_brands(self.brand_repo, workspace_ids),
            )
        except WorkspaceBrandDiscoveryError as exc:
            # A partial workspace snapshot is not authoritative absence. Keep
            # existing schedulers running and retry discovery on the next sync.
            logger.error(
                "scheduler.sync incomplete workspace brand discovery; "
                "preserving existing schedulers reason=%s",
                str(exc),
            )
            return
        active_id_set = set(active_ids)
        for brand in brands:
            status = _brand_status_value(brand)
            if status != "active":
                logger.debug(
                    "scheduler.sync skipping brand: name=%s status=%r reason=not_active",
                    getattr(brand, "name", "?"),
                    status,
                )
                continue

            if brand.id not in self._schedulers:
                ai_profile = (
                    self.ai_repo.find_by_id(brand.ai_profile_id)
                    if brand.ai_profile_id else None
                )
                if not ai_profile:
                    logger.warning(
                        "scheduler.sync skipping brand: name=%s reason=no_ai_profile "
                        "ai_profile_id=%r",
                        getattr(brand, "name", "?"),
                        getattr(brand, "ai_profile_id", None),
                    )
                    continue
                scheduler = BrandScheduler(
                    brand, ai_profile, self._container,
                    job_service=self._job_service,
                    event_bus=self._event_bus,
                    event_loop=self._event_loop,
                    supabase_client=self._supabase_client,
                    redis_client=self._redis_client,
                )
                self._schedulers[brand.id] = scheduler
                await scheduler.start()

        try:
            from services.director import director
            if director and hasattr(director, "enqueue_event"):
                director.enqueue_event("brand_scheduler_sync", {
                    "total_brands": len(brands),
                    "active_brands": len(active_id_set),
                    "workspaces": len(workspace_ids),
                    "schedulers_running": len(self._schedulers),
                })
        except Exception:
            pass

        for bid in list(self._schedulers.keys()):
            if bid not in active_id_set:
                self._schedulers[bid].stop()
                del self._schedulers[bid]

        self._sync_count += 1

    def _sync_loop(self) -> None:
        while self._running:
            for _ in range(300):
                if not self._running:
                    break
                time.sleep(1)
            if not self._running:
                break
            try:
                asyncio.run(self._sync_brands())
            except Exception as e:
                logger.error("Sync error: %s", e)

    async def trigger_for_brand(
        self, brand_id: str, idempotency_key: Optional[str] = None,
    ) -> dict:
        scheduler = self._schedulers.get(brand_id)
        if not scheduler:
            await self._sync_brands()
            scheduler = self._schedulers.get(brand_id)
        if not scheduler:
            return {"ok": False, "error": f"No scheduler for brand '{brand_id}'"}
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, scheduler.trigger_manual, idempotency_key)

    async def trigger_all(self) -> dict:
        results = {bid: s.trigger_manual() for bid, s in self._schedulers.items()}
        failures = [
            bid for bid, result in results.items()
            if not isinstance(result, dict) or not result.get("ok", False)
        ]
        return {
            "ok": not failures,
            "results": results,
            "brands_triggered": len(results) - len(failures),
            "brands_failed": failures,
        }

    def get_all_status(self) -> list[dict]:
        return [s.get_status() for s in self._schedulers.values()]

    def get_status_for_brand(self, brand_id: str) -> dict:
        s = self._schedulers.get(brand_id)
        return s.get_status() if s else {"error": f"No scheduler for brand '{brand_id}'"}

    def get_stats(self) -> dict:
        return {
            "brands_active": len(self._schedulers),
            "sync_count": self._sync_count,
            "total_posts_published": sum(
                s._posts_published for s in self._schedulers.values()
            ),
            "total_posts_failed": sum(
                s._posts_failed for s in self._schedulers.values()
            ),
            "total_dead_letter": sum(
                s._dead_letter_queue.get_count() for s in self._schedulers.values()
            ),
        }

    def health_check(self) -> dict:
        stats = self.get_stats()
        status = "healthy"
        if stats["brands_active"] == 0:
            status = "idle"
        elif (
            stats["total_posts_failed"] > stats["total_posts_published"] * 0.3
            and stats["total_posts_published"] > 5
        ):
            status = "degraded"
        return {"status": status, "stats": stats}


__all__ = [
    "BrandScheduler",
    "BrandSchedulerManager",
    "_emit_dashboard_event",
    "DistributedLock",
    "DeadLetterQueue",
    "DeadLetterQueueCountCache",
    "get_dead_letter_count_cache",
    "SupabaseCircuitBreaker",
    "SchedulerMetrics",
]
