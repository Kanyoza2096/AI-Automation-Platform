"""
Event Consumer Service — The Reactive Brain.

Listens to ALL events and triggers appropriate actions:
- backup_completed(failed) → Director recovery task
- engine_alert(critical) → Escalation
- trend_detected → ConditionEngine analysis
- task_failed(3x) → Auto-incident
- post_published → Engagement tracking
- content_failed(3x) → Investigation

This is what makes the system SELF-HEALING.
"""

from __future__ import annotations

import json
import logging
import random
import threading
import time
import asyncio
import inspect
from concurrent.futures import Future, ThreadPoolExecutor
import uuid
import hashlib
from collections import defaultdict, deque
from datetime import datetime, timezone, timedelta
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger("kanyoza.event_consumer")


class EventConsumer:
    """Central event consumer — reacts to events autonomously."""

    # ═══════════════════════════════════════════════════════════════
    # THRESHOLDS
    # ═══════════════════════════════════════════════════════════════

    FAILURE_THRESHOLD = 3           # After 3 failures, escalate
    CRITICAL_ALERT_COOLDOWN = 1800  # 30 min between critical alerts
    EVENT_FLOOD_THRESHOLD = 50      # Max events per minute per service
    CORRELATION_WINDOW = 300        # 5 min window for correlation
    MAX_EVENT_AGE_HOURS = 24       # Reactive consumer must not drain stale history

    # The only event columns this consumer reads. Everything else the poll would
    # otherwise transfer (claim bookkeeping, producer provenance, envelope ids)
    # is written by this class or verified elsewhere.
    POLLED_EVENT_COLUMNS = "id,event_type,source_service,payload,created_at"

    # Empty polls are the common case; each one is a database round trip.
    IDLE_POLL_MIN_SECONDS = 10.0    # First empty poll waits the historical 10s
    IDLE_POLL_MAX_SECONDS = 30.0    # Ceiling while the durable backlog is empty
    POLL_ERROR_BACKOFF_MAX_SECONDS = 60.0
    POLL_JITTER_RATIO = 0.15
    DIRECTOR_MISSION_EVENT_WORKERS = 2

    def __init__(
        self,
        shared_bus=None,
        supabase_client=None,
        *,
        sleep_func: Optional[Callable[[float], None]] = None,
        scheduled_mission_processor_factory: Optional[Callable[..., Any]] = None,
    ):
        self.shared_bus = shared_bus
        self.supabase = supabase_client
        self._scheduled_mission_processor_factory = scheduled_mission_processor_factory

        self._running = False
        self._thread = None
        self._sleep: Callable[[float], None] = sleep_func or time.sleep

        # Failure tracking
        self._failure_counts: Dict[str, int] = defaultdict(int)
        self._last_alert_time: Dict[str, float] = {}

        # Event history for correlation
        self._recent_events: deque = deque(maxlen=500)
        self._event_counts: Dict[str, int] = defaultdict(int)
        self._event_window_start = time.monotonic()
        self._recent_events_lock = threading.Lock()

        # Director mission planning is slow external work. Keep it off the
        # polling thread and bound concurrency so old retries cannot serialize
        # every newer event or create an unbounded in-memory queue.
        self._director_mission_lock = threading.Lock()
        self._director_mission_executor: ThreadPoolExecutor | None = None
        self._director_mission_futures: set[Future] = set()

        # Correlation rules
        self._correlations = []
        self._consumer_id = f"event-consumer:{uuid.uuid4().hex}"

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(
            target=self._consume_loop,
            name="event-consumer",
            daemon=True,
        )
        self._thread.start()
        logger.info("🔌 Event Consumer started — system is now reactive")

    def stop(self) -> None:
        self._running = False
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3)
        with self._director_mission_lock:
            executor = self._director_mission_executor
            self._director_mission_executor = None
        if executor is not None:
            # Do not hold service shutdown hostage to an in-flight provider
            # call. Running tasks retain their durable event claim and finish
            # or become eligible for lease-based recovery after process exit.
            executor.shutdown(wait=False, cancel_futures=False)

    def _submit_director_mission_event(self, event: Dict[str, Any]) -> bool:
        """Submit one claimed Director mission event to the bounded worker pool."""
        event_id = event.get("id")
        with self._director_mission_lock:
            active = {future for future in self._director_mission_futures if not future.done()}
            self._director_mission_futures = active
            if len(active) >= self.DIRECTOR_MISSION_EVENT_WORKERS:
                return False
            if self._director_mission_executor is None:
                self._director_mission_executor = ThreadPoolExecutor(
                    max_workers=self.DIRECTOR_MISSION_EVENT_WORKERS,
                    thread_name_prefix="director-mission-event",
                )
            future = self._director_mission_executor.submit(
                self._process_director_mission_event, event,
            )
            self._director_mission_futures.add(future)
        future.add_done_callback(
            lambda completed, claimed_event_id=event_id:
                self._director_mission_event_completed(completed, claimed_event_id)
        )
        return True

    def _process_director_mission_event(self, event: Dict[str, Any]) -> None:
        event_id = event.get("id")
        try:
            self._process_event(event)
        except Exception:
            logger.exception(
                "Director mission event processing failed event_id=%s; releasing claim",
                event_id,
            )
            self._release_event_claim(event_id)

    def _director_mission_event_completed(
        self, future: Future, event_id: Any,
    ) -> None:
        try:
            future.result()
        except Exception:
            logger.exception(
                "Director mission event worker failed event_id=%s", event_id,
            )
            self._release_event_claim(event_id)
        finally:
            with self._director_mission_lock:
                self._director_mission_futures.discard(future)

    def _consume_loop(self) -> None:
        idle_delay = self.IDLE_POLL_MIN_SECONDS
        error_delay = self.IDLE_POLL_MIN_SECONDS
        while self._running:
            try:
                processed = self._poll_events() or 0
            except Exception:
                logger.exception("Event Consumer error")
                self._sleep(self._jittered_delay(error_delay))
                error_delay = self._next_backoff(
                    error_delay, self.POLL_ERROR_BACKOFF_MAX_SECONDS,
                )
                continue
            error_delay = self.IDLE_POLL_MIN_SECONDS
            try:
                self._check_correlations()
                self._check_rate_limits()
            except Exception:
                logger.exception("Event Consumer error")

            if processed:
                # Work was available: reset the idle ladder. Deliberately keep
                # the historical minimum interval between polls - a handler that
                # rejects an event releases its claim, which makes the same row
                # immediately re-claimable, so re-polling with no delay would
                # turn one stuck event into a claim/release storm.
                idle_delay = self.IDLE_POLL_MIN_SECONDS
                self._sleep(self._jittered_delay(idle_delay))
                continue

            self._sleep(self._jittered_delay(idle_delay))
            idle_delay = self._next_backoff(idle_delay, self.IDLE_POLL_MAX_SECONDS)

    @staticmethod
    def _next_backoff(current: float, maximum: float) -> float:
        """Grow a poll delay with a ceiling; never shrink below the base."""
        return min(maximum, max(EventConsumer.IDLE_POLL_MIN_SECONDS, current * 2.0))

    @staticmethod
    def _jittered_delay(delay: float) -> float:
        """Desynchronize replicas while keeping the delay bounded."""
        spread = EventConsumer.POLL_JITTER_RATIO
        return delay * random.uniform(1.0 - spread, 1.0 + spread)

    def _poll_events(self) -> int:
        """Poll for new events and react. Returns the number of events dispatched.

        Raises on a failed poll so the loop can apply bounded error backoff.
        Claim/lease/acknowledgement semantics are unchanged: an event is only
        processed after this consumer owns the claim.
        """
        if not self.supabase:
            return 0

        # SharedEventBus v2 writes to the canonical `events` table and
        # uses `event_type`; the legacy consumer used the removed
        # `shared_event_bus`/`event_name` contract and therefore silently
        # missed every cross-process event.
        #
        # Only these columns are transferred: the consumer never reads the claim
        # bookkeeping it just wrote, and it never inspects producer provenance,
        # so selecting them would only move dead bytes on every poll.
        now = datetime.now(timezone.utc)
        cutoff = (now - timedelta(minutes=5)).isoformat()
        event_cutoff = (now - timedelta(hours=self.MAX_EVENT_AGE_HOURS)).isoformat()
        result = self.supabase.table("events") \
            .select(self.POLLED_EVENT_COLUMNS) \
            .eq("processed", False) \
            .gte("created_at", event_cutoff) \
            .or_(f"claimed_at.is.null,claimed_at.lt.{cutoff}") \
            .order("created_at") \
            .limit(100) \
            .execute()

        dispatched = 0
        for event in result.data or []:
            event_id = event.get("id")
            if not event_id or not self._claim_event(event_id):
                continue
            normalized = dict(event)
            normalized.setdefault("event_name", normalized.get("event_type", ""))
            normalized.setdefault("source_service", normalized.get("source", "unknown"))
            if normalized["event_name"] == "director.scheduled_content_mission.requested":
                if not self._submit_director_mission_event(normalized):
                    # Leave durable work pending when both bounded slots are
                    # occupied. It will be claimed on a later poll; other event
                    # types in this batch can continue immediately.
                    self._release_event_claim(event_id)
                    continue
            else:
                self._process_event(normalized)
            dispatched += 1
        return dispatched

    def _process_event(self, event: Dict[str, Any]) -> None:
        """Process a single event and trigger appropriate reaction."""
        event_name = event.get("event_name", "")
        event_id = event.get("id")
        source = event.get("source_service", "unknown")

        raw_payload = event.get("payload", {})
        if isinstance(raw_payload, dict):
            # Supabase JSONB columns are already decoded by the client.
            payload = raw_payload
        elif isinstance(raw_payload, str):
            try:
                payload = json.loads(raw_payload)
            except json.JSONDecodeError:
                payload = {}
        else:
            payload = {}

        # Track for correlation
        with self._recent_events_lock:
            self._recent_events.append({
                "event_name": event_name,
                "source": source,
                "payload": payload,
                "timestamp": datetime.now(timezone.utc),
            })

        # ═══════════════════════════════════════════════════════
        # REACT TO EVENTS
        # ═══════════════════════════════════════════════════════

        if event_name == "backup_completed" and payload.get("status") == "failed":
            self._handle_backup_failure(payload)

        elif event_name == "engine_alert" and payload.get("status") == "critical":
            if not self._handle_critical_alert(
                payload,
                event_id=event_id,
                source=source,
                created_at=event.get("created_at"),
            ):
                logger.warning(
                    "Director incident intake retained for retry event_id=%s",
                    event_id,
                )
                self._release_event_claim(event_id)
                return

        elif event_name == "engine_alert" and payload.get("status") == "warning":
            if not self._handle_sustained_warning(
                payload, event_id=event_id, source=source,
                created_at=event.get("created_at"),
            ):
                logger.warning(
                    "Director sustained-warning intake retained for retry event_id=%s",
                    event_id,
                )
                self._release_event_claim(event_id)
                return

        elif event_name == "trend_detected":
            self._handle_trend(payload)

        elif event_name == "task_failed":
            self._handle_task_failure(payload)

        elif event_name == "content_failed":
            self._handle_content_failure(payload)

        elif event_name == "post_published":
            self._handle_post_published(payload)

        elif event_name == "service_heartbeat":
            self._handle_heartbeat(payload)

        elif event_name == "heal_command":
            if not self._handle_heal_command(payload):
                logger.warning("heal_command retained for retry event_id=%s", event_id)
                self._release_event_claim(event_id)
                return

        elif event_name == "director.automation_job_recovery.requested":
            if not self._handle_director_job_recovery_request(payload):
                logger.warning("Director job recovery request retained for retry event_id=%s", event_id)
                self._release_event_claim(event_id)
                return

        elif event_name == "director.scheduled_content_mission.requested":
            if not self._handle_scheduled_content_mission_request(payload):
                logger.warning(
                    "Scheduled Director mission request retained for retry event_id=%s",
                    event_id,
                )
                self._release_event_claim(event_id)
                return

        # Mark as processed only after the handler has accepted the event.
        self._mark_processed(event_id)

    def _handle_scheduled_content_mission_request(self, payload: Dict[str, Any]) -> bool:
        """Persist a tenant-scoped scheduled request; never admit or execute it.

        The durable inbox RPC is service-role-only and verifies brand ownership.
        An unavailable Director store or migration leaves the source event
        unacknowledged so EventConsumer can retry it after recovery.
        """
        try:
            from services.director.scheduled_mission_requests import (
                validate_director_mission_request,
            )

            # A scheduled_posts lease is transport metadata, never part of the
            # fingerprinted or durable Director request payload.
            event_payload = dict(payload) if isinstance(payload, dict) else payload
            source_claim = (
                event_payload.pop("_source_claim", None)
                if isinstance(event_payload, dict) else None
            )
            request = validate_director_mission_request(event_payload)
            scheduled_post_source = request.get("source_record")
            scheduled_post_lease_token = None
            scheduled_post_lease_invalid = False
            if isinstance(scheduled_post_source, dict):
                if (
                    not isinstance(source_claim, dict)
                    or not isinstance(source_claim.get("lease_token"), str)
                    or not source_claim.get("lease_token").strip()
                ):
                    logger.error(
                        "Scheduled-post Director event missing transient source lease request_id=%s",
                        request.get("request_id"),
                    )
                    scheduled_post_lease_invalid = True
                else:
                    scheduled_post_lease_token = source_claim["lease_token"]

            async def persist_request() -> bool:
                from services.director import get_director

                director = await get_director()
                store = getattr(director, "store", None) if director else None
                supabase = getattr(store, "supabase", None) if store else None
                if supabase is None:
                    logger.warning(
                        "Director inbox unavailable: Director service store is not ready"
                    )
                    return False
                if scheduled_post_lease_token is not None:
                    rpc_name = "record_director_scheduled_post_mission_request"
                    rpc_args = {
                        "p_request": request,
                        "p_lease_token": scheduled_post_lease_token,
                    }
                else:
                    rpc_name = (
                        "record_director_manual_mission_request"
                        if request.get("trigger_source") == "manual"
                        else "record_director_scheduled_mission_request"
                    )
                    rpc_args = {"p_request": request}
                async def persist_intake_hold(reason_code: str) -> bool:
                    try:
                        hold_response = await asyncio.to_thread(
                            lambda: supabase.rpc(
                                "record_director_scheduled_mission_intake_hold",
                                {
                                    "p_request": request,
                                    "p_reason_code": reason_code,
                                },
                            ).execute()
                        )
                        hold_receipt = getattr(hold_response, "data", None)
                        if isinstance(hold_receipt, list):
                            hold_receipt = hold_receipt[0] if hold_receipt else None
                        if isinstance(hold_receipt, str):
                            try:
                                hold_receipt = json.loads(hold_receipt)
                            except json.JSONDecodeError:
                                hold_receipt = None
                        if not isinstance(hold_receipt, dict) or hold_receipt.get("held") is not True:
                            logger.error(
                                "Director intake conflict hold was not durable request_id=%s reason=%s",
                                request.get("request_id"), reason_code,
                            )
                            return False
                    except Exception:
                        logger.exception(
                            "Director intake conflict hold persistence failed request_id=%s",
                            request.get("request_id"),
                        )
                        return False
                    logger.error(
                        "Director scheduled intake held for reconciliation request_id=%s reason=%s",
                        request.get("request_id"), reason_code,
                    )
                    return True

                if scheduled_post_lease_invalid:
                    return await persist_intake_hold("scheduled_post_source_or_lease_invalid")

                try:
                    response = await asyncio.to_thread(
                        lambda: supabase.rpc(rpc_name, rpc_args).execute()
                    )
                except Exception as exc:
                    error_text = str(exc)
                    raised_reason = next(
                        (
                            reason for reason in (
                                "scheduled_post_claim_lease_invalid",
                                "scheduled_post_source_row_missing",
                                "scheduled_post_source_identity_conflict",
                                "scheduled_post_replay_identity_conflict",
                            )
                            if reason in error_text
                        ),
                        None,
                    )
                    if raised_reason == "scheduled_post_claim_lease_invalid":
                        # A stale event no longer owns the source lease. Ack this delivery;
                        # after lease recovery the scheduler reclaims
                        # the row and emits a fresh event with the new token.
                        logger.warning(
                            "Scheduled-post Director event lease expired; awaiting fresh scheduler claim request_id=%s",
                            request.get("request_id"),
                        )
                        return True
                    if (
                        request.get("trigger_source") != "manual"
                        and raised_reason in {
                            "scheduled_post_source_row_missing",
                            "scheduled_post_source_identity_conflict",
                            "scheduled_post_replay_identity_conflict",
                        }
                    ):
                        return await persist_intake_hold(raised_reason)
                    raise
                receipt = getattr(response, "data", None)
                if isinstance(receipt, list):
                    receipt = receipt[0] if receipt else None
                if isinstance(receipt, str):
                    try:
                        receipt = json.loads(receipt)
                    except json.JSONDecodeError:
                        return False
                if (
                    not isinstance(receipt, dict)
                    or receipt.get("received") is not True
                    or receipt.get("request_id") != request.get("request_id")
                ):
                    reason_code = (
                        receipt.get("error")
                        if isinstance(receipt, dict)
                        else "receipt_missing"
                    )
                    permanent_intake_errors = {
                        "idempotency_fingerprint_conflict",
                        "automation_job_scope_or_state_mismatch",
                        "brand_workspace_mismatch",
                        "request_identity_conflict",
                        "request_identity_invalid",
                        "request_schema_invalid",
                        "scheduled_post_source_or_lease_invalid",
                        "scheduled_post_source_identity_invalid",
                        "scheduled_post_source_timestamp_invalid",
                        "scheduled_post_request_identity_invalid",
                        "scheduled_post_source_row_missing",
                        "scheduled_post_source_identity_conflict",
                        "scheduled_post_replay_identity_conflict",
                    }
                    if (
                        request.get("trigger_source") != "manual"
                        and reason_code in permanent_intake_errors
                    ):
                        # A deterministic identity/scope rejection cannot be
                        # repaired by redelivery. Persist a durable hold record
                        # before acknowledging the source event; if that write
                        # fails, retain the event for retry.
                        return await persist_intake_hold(str(reason_code))

                    logger.error(
                        "Director inbox rejected request_id=%s error=%s",
                        request.get("request_id"),
                        reason_code,
                    )
                    return False

                logger.info(
                    "Director request persisted request_id=%s source=%s replayed=%s status=%s",
                    receipt.get("request_id"),
                    request.get("trigger_source", "scheduled"),
                    bool(receipt.get("replayed")),
                    receipt.get("status"),
                )

                # The durable inbox receipt starts Director-owned planning.
                # The processor may policy-admit the canonical mission and,
                # behind the separate workload flag, brand allowlist, and live
                # workload grant, dispatch a bounded advisory swarm. Any publish
                # handoff remains a separate capability and Action Kernel path.
                processor_factory = self._scheduled_mission_processor_factory
                if processor_factory is None:
                    from services.director.scheduled_mission_processor import (
                        ScheduledMissionProposalProcessor,
                    )
                    processor_factory = ScheduledMissionProposalProcessor
                processor = processor_factory(
                    director_store=store,
                    supabase_client=supabase,
                )
                logger.info(
                    "Director processor handoff request_id=%s processor_module=%s store_present=%s supabase_present=%s",
                    request.get("request_id"),
                    type(processor).__module__,
                    store is not None,
                    supabase is not None,
                )
                processed = await processor.process(request)
                logger.info(
                    "Director processor handoff result request_id=%s processed=%s",
                    request.get("request_id"),
                    bool(processed),
                )
                if not processed:
                    logger.warning(
                        "Director proposal not yet durable; request remains retryable request_id=%s",
                        request.get("request_id"),
                    )
                    return False
                return True

            return asyncio.run(persist_request())
        except Exception as exc:
            logger.warning(
                "Director request intake failed; event will be retried: %s",
                str(exc)[:240],
            )
            return False

    def _release_event_claim(self, event_id: Any) -> None:
        """Release a failed handler claim so the durable event can be retried."""
        try:
            self.supabase.table("events").update({
                "claimed_by": None,
                "claimed_at": None,
            }).eq("id", event_id).eq("claimed_by", self._consumer_id).execute()
        except Exception:
            logger.exception("Failed to release event claim id=%s", event_id)

    @staticmethod
    def _is_valid_director_job_recovery_request(payload: Dict[str, Any]) -> bool:
        """Validate both recovery triggers without granting execution authority."""
        if not isinstance(payload, dict):
            return False
        trigger = payload.get("trigger")
        stale_backlog = trigger == "automation_job_stale_backlog"
        if (
            trigger not in {
                "automation_job_failure_threshold",
                "automation_job_stale_backlog",
            }
            or payload.get("recovery_mode") != "bounded_advisory_sweep"
            or payload.get("automatic_retry") is not False
            or payload.get("publication_replay_allowed") is not False
        ):
            return False

        def valid_count(value: Any) -> bool:
            return isinstance(value, int) and not isinstance(value, bool) and value >= 0

        failed = payload.get("failed_jobs")
        stale = payload.get("stale_jobs", 0)
        retry_pending = payload.get("retry_pending_jobs", 0)
        age = payload.get("oldest_active_minutes", 0)
        if (
            not str(payload.get("correlation_id") or "").strip()
            or not valid_count(failed)
            or not valid_count(stale)
            or not valid_count(retry_pending)
            or isinstance(age, bool)
            or not isinstance(age, (int, float))
            or age < 0
        ):
            return False
        if stale_backlog:
            return stale + retry_pending > 0 and age >= 360
        return failed >= 9

    def _handle_director_job_recovery_request(self, payload: Dict[str, Any]) -> bool:
        """Idempotently admit an advisory platform recovery mission.

        This stage never retries/quarantines jobs and never replays publication.
        Admitted diagnosis tasks remain approval_required; Director may run only
        their separate read-only advisory specialists, never task execution actions.
        """
        if not self._is_valid_director_job_recovery_request(payload):
            logger.error("Rejecting malformed or unsafe Director recovery request")
            return True
        stale_backlog_request = payload.get("trigger") == "automation_job_stale_backlog"
        correlation_id = str(payload.get("correlation_id") or "").strip()

        intelligence = payload.get("failure_intelligence")
        if not isinstance(intelligence, dict) or intelligence.get("status") != "available":
            logger.warning("Director recovery admission deferred: failure intelligence unavailable")
            return False
        categories = intelligence.get("categories")
        if not isinstance(categories, dict) or not categories:
            logger.info("Director recovery request accepted with no classified failed jobs")
            return True

        try:
            allowed_categories = {
                "caption_quality", "voice_compliance", "evidence_grounding",
                "semantic_validation", "gateway_caller_policy",
                "provider_availability", "unclassified", "stale_backlog",
            }
            ranked = sorted(
                (
                    (name, item)
                    for name, item in categories.items()
                    if (
                        isinstance(name, str)
                        and name in allowed_categories
                        and isinstance(item, dict)
                        and isinstance(item.get("count"), int)
                        and not isinstance(item.get("count"), bool)
                        and item["count"] > 0
                    )
                ),
                key=lambda pair: (-pair[1]["count"], pair[0]),
            )[:8]
            if not ranked:
                return True

            namespace = uuid.UUID("c7c2e8c2-0b8a-4c17-8a10-40ef8c8fcb13")
            # Correlation IDs identify deliveries, not failure episodes. Build a
            # stable cohort identity from the actual failed job IDs so repeated
            # threshold probes/restarts cannot create parallel missions.
            cohort_job_ids = sorted({
                str(job_id)[:128]
                for details in categories.values()
                if isinstance(details, dict)
                for job_id in (details.get("job_ids") or [])
                if isinstance(job_id, (str, int)) and str(job_id).strip()
            })
            if not cohort_job_ids:
                logger.warning("Director recovery admission deferred: no failed job identities")
                return False
            cohort_digest = hashlib.sha256(
                json.dumps(cohort_job_ids, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            mission_id = str(uuid.uuid5(namespace, f"automation-job-recovery-cohort:{cohort_digest}"))
            idempotency_key = f"job-recovery-cohort:{cohort_digest}"[:160]
            tasks = []
            for category, details in ranked:
                task_id = str(uuid.uuid5(namespace, f"{mission_id}:{category}"))
                title = f"Diagnose failed automation jobs: {category}"[:180]
                task_payload = {
                    "id": task_id,
                    "mission_id": mission_id,
                    "scope_type": "platform",
                    "workspace_id": None,
                    "status": "approval_required",
                    "title": title,
                    "description": (
                        "Read-only diagnosis of failed automation jobs in this failure category. "
                        "Return evidence and recommendations only; do not retry, quarantine, publish, "
                        "or replay any job."
                    ),
                    "task_type": "automation_job_failure_diagnosis",
                    "failure_category": category[:120],
                    "failed_job_count": min(int(details.get("count") or 0), 500),
                    "job_ids": [
                        str(value)[:128]
                        for value in (details.get("job_ids") or [])[:20]
                        if isinstance(value, (str, int)) and str(value).strip()
                    ],
                    "recovery_proposals": [
                        item for item in (details.get("recovery_proposals") or [])[:20]
                        if isinstance(item, dict)
                    ],
                    "automatic_retry": False,
                    "publication_replay_allowed": False,
                }
                tasks.append({
                    "id": task_id,
                    "workspace_id": None,
                    "scope_type": "platform",
                    "status": "approval_required",
                    "payload": task_payload,
                })

            # The cohort's failed-job identities define the admission identity.
            # Counts, category rankings, proposals, and other diagnostic details
            # can legitimately change between deliveries for the same cohort;
            # they must not turn a replay into an idempotency conflict. The first
            # admitted task snapshot remains canonical in the database.
            canonical = json.dumps({
                "contract": "platform-recovery-cohort-v1",
                "mission_id": mission_id,
                "cohort_job_ids": cohort_job_ids,
                "automatic_retry": False,
                "publication_replay_allowed": False,
            }, sort_keys=True, separators=(",", ":"))
            fingerprint = hashlib.sha256(canonical.encode("utf-8")).hexdigest()

            async def admit_and_dispatch():
                from services.director import get_director
                from services.director.orchestration.store import MissionRuntimeStore
                from services.director.orchestration.runtime import MissionOrchestrationRuntime
                from services.director.orchestration.contracts import AdapterRegistry
                from services.director.orchestration.swarm_planning import SwarmCandidate
                from services.director.orchestration.automation_job_diagnostics_adapter import (
                    AutomationJobDiagnosticsMissionAdapter,
                )
                from services.job_stats_service import JobStatsService

                director = await get_director()
                if director is None or getattr(director, "store", None) is None:
                    raise RuntimeError("director_runtime_unavailable")
                runtime_store = MissionRuntimeStore(director.store)
                admitted = await runtime_store.admit_platform_recovery_mission(
                    idempotency_key=idempotency_key,
                    mission_id=mission_id,
                    request_fingerprint=fingerprint,
                    correlation_id=correlation_id,
                    tasks=tasks,
                )
                if not isinstance(admitted, dict) or admitted.get("error"):
                    return admitted

                # On replay, the admission RPC returns the task IDs from the
                # original durable snapshot. Do not dispatch newly observed
                # categories that were not part of that admitted mission.
                admitted_task_ids = admitted.get("task_ids")
                if (
                    not isinstance(admitted_task_ids, list)
                    or not admitted_task_ids
                    or any(not isinstance(value, str) or not value for value in admitted_task_ids)
                ):
                    return {"error": "platform_recovery_admission_task_ids_invalid"}
                admitted_task_id_set = set(admitted_task_ids)
                admitted_tasks = [
                    task for task in tasks if task.get("id") in admitted_task_id_set
                ]

                # Platform-only runtime: no synthetic workspace and no
                # workspace-bound adapters.
                supabase_client = getattr(director.store, "supabase", None)
                if supabase_client is None:
                    raise RuntimeError("platform_recovery_supabase_client_unavailable")

                async def run_failed_job_sweep():
                    from services.failed_job_sweep import sweep_failed_automation_jobs
                    from services.job_service import JobService

                    result = await sweep_failed_automation_jobs(
                        job_service=JobService(supabase_client=supabase_client),
                        batch_size=25,
                    )
                    logger.warning(
                        "director_failed_job_sweep_result mission_id=%s requeued=%d archived=%d protected=%d",
                        mission_id,
                        int(result.get("requeued_count") or 0),
                        int(result.get("archived_count") or 0),
                        int(result.get("protected_count") or 0),
                    )
                    return result

                registry = AdapterRegistry()
                registry.register(AutomationJobDiagnosticsMissionAdapter(
                    job_stats_service=JobStatsService(supabase_client=supabase_client)
                ))
                runtime = MissionOrchestrationRuntime(store=runtime_store, adapters=registry)
                current = await runtime.load_snapshot(mission_id=mission_id, workspace_id=None)
                if current.status in {"completed", "partial", "failed", "cancelled"}:
                    # Redelivery for an already-finalized cohort must still sweep
                    # any newly failed jobs, but must not respawn agents into a
                    # terminal mission (the state machine correctly rejects that).
                    if not stale_backlog_request:
                        await run_failed_job_sweep()
                    logger.info(
                        "director_recovery_terminal_mission_sweep_only mission_id=%s status=%s",
                        mission_id,
                        current.status,
                    )
                    return admitted
                existing_agents = dict(current.state_snapshot.get("agents") or {})
                candidates = []
                task_inputs = {}
                for index, task in enumerate(admitted_tasks):
                    payload_data = task.get("payload") or {}
                    task_id = str(task.get("id") or "")
                    identity = hashlib.sha256(
                        f"{mission_id}|{task_id}".encode("utf-8")
                    ).hexdigest()
                    agent_id = f"jobdiag-{identity[:20]}"
                    task_inputs[task_id] = {
                        "failure_category": payload_data.get("failure_category"),
                        "job_ids": payload_data.get("job_ids") or [],
                    }
                    if agent_id in existing_agents:
                        continue
                    candidates.append(SwarmCandidate(
                        agent_id=agent_id,
                        task_id=task_id,
                        engine_id="automation_job_diagnostics",
                        capability="automation.jobs.diagnose",
                        role="read-only-failure-diagnostician",
                        priority=max(0, 100 - index),
                        estimated_tokens=300,
                    ))

                # Execute any previously admitted-but-not-started specialist
                # on event redelivery, without creating duplicate agent records.
                prefix_digest = hashlib.sha256(correlation_id.encode("utf-8")).hexdigest()[:16]

                async def execute_spawned(snapshot, wave_index):
                    agents = dict(snapshot.state_snapshot.get("agents") or {})
                    for agent_id, agent in agents.items():
                        task_id = str((agent or {}).get("task_id") or "")
                        if (agent or {}).get("status") != "spawned" or task_id not in task_inputs:
                            continue
                        try:
                            await runtime.execute_agent(
                                mission_id=mission_id,
                                workspace_id=None,
                                agent_id=agent_id,
                                objective=(
                                    "Refresh read-only evidence for this automation-job failure category. "
                                    "Identify current failed job IDs, likely common causes, and safe next "
                                    "checks. Do not retry, quarantine, publish, or replay any job."
                                ),
                                inputs=task_inputs[task_id],
                                idempotency_prefix=f"jr-{prefix_digest}-{wave_index}-{agent_id[-8:]}",
                                correlation_id=correlation_id,
                                timeout_seconds=20,
                            )
                        except Exception:
                            logger.exception(
                                "director_platform_recovery_specialist_failed mission_id=%s agent_id=%s",
                                mission_id, agent_id,
                            )

                await execute_spawned(current, 0)
                wave = 0
                while candidates and wave < 2:
                    batch, candidates = candidates[:4], candidates[4:]
                    await runtime.spawn_swarm(
                        mission_id=mission_id,
                        workspace_id=None,
                        task_ids=[item.task_id for item in batch],
                        candidates=batch,
                        complexity_score=min(1.0, max(0.125, len(batch) / 8)),
                        idempotency_prefix=f"jr-{prefix_digest}-{wave}",
                        correlation_id=correlation_id,
                    )
                    snapshot = await runtime.load_snapshot(mission_id=mission_id, workspace_id=None)
                    await execute_spawned(snapshot, wave + 1)
                    wave += 1

                # The specialist remains read-only. A separate governed executor
                # may queue only allowlisted provider-availability jobs after a
                # fresh live gateway probe and a transactional DB recheck.
                provider_job_ids = list(dict.fromkeys(
                    job_id
                    for task_input in task_inputs.values()
                    if task_input.get("failure_category") == "provider_availability"
                    for job_id in task_input.get("job_ids", [])
                ))[:8]
                if provider_job_ids and not stale_backlog_request:
                    from services.governed_provider_recovery import (
                        recover_provider_availability_jobs,
                    )
                    from services.job_service import JobService

                    recovery_result = await recover_provider_availability_jobs(
                        job_ids=provider_job_ids,
                        recovery_key_prefix=correlation_id,
                        job_service=JobService(supabase_client=supabase_client),
                        max_jobs=8,
                    )
                    logger.warning(
                        "director_governed_provider_recovery_result mission_id=%s status=%s queued=%d rejected=%d",
                        mission_id,
                        recovery_result.get("status"),
                        len(recovery_result.get("queued") or []),
                        len(recovery_result.get("rejected") or []),
                    )

                # Failure-threshold events retain their existing governed sweep.
                # Stale-backlog events are strictly diagnostic: never sweep/requeue.
                if not stale_backlog_request:
                    await run_failed_job_sweep()

                # Recovery diagnosis is advisory. Close the mission as
                # partial once all specialists have finished; canonical tasks
                # deliberately remain approval_required for governed review.
                finalized = await runtime.finalize_advisory_mission(
                    mission_id=mission_id,
                    workspace_id=None,
                    idempotency_key=f"advisory-diagnosis-complete:{mission_id}",
                    correlation_id=correlation_id,
                )
                logger.warning(
                    "director_platform_recovery_specialists_dispatched mission_id=%s admitted_tasks=%d spawned_candidates=%d status=%s correlation_id=%s",
                    mission_id, len(admitted_tasks), min(8, len(admitted_tasks)), finalized.status, correlation_id,
                )
                return admitted

            result = asyncio.run(admit_and_dispatch())
            if not isinstance(result, dict) or result.get("error"):
                logger.error("Platform recovery mission admission/dispatch rejected: %s", result)
                return False
            logger.warning(
                "director_platform_recovery_mission_admitted mission_id=%s tasks=%d replayed=%s correlation_id=%s",
                result.get("mission_id"), len(result.get("task_ids") or []),
                bool(result.get("replayed")), correlation_id,
            )
            return True
        except Exception:
            logger.exception("Director platform recovery mission admission failed")
            return False

    def _handle_backup_failure(self, payload: Dict[str, Any]) -> None:
        """Backup failed — track and escalate if repeated."""
        key = "backup_failure"
        self._failure_counts[key] += 1
        count = self._failure_counts[key]

        logger.warning(f"💾 Backup failure #{count}")

        if count >= self.FAILURE_THRESHOLD:
            # Escalate to Director
            self.shared_bus.publish("engine_alert", {
                "engine": "backup",
                "status": "critical",
                "message": f"Backup failed {count} times consecutively",
            })
            self._failure_counts[key] = 0  # Reset after escalation

    def _handle_sustained_warning(
        self,
        payload: Dict[str, Any],
        *,
        event_id: Any,
        source: str,
        created_at: Any = None,
    ) -> bool:
        """Admit only repeated same-engine warnings as a read-only investigation."""
        engine = payload.get("engine")
        if not isinstance(engine, str) or not engine.strip():
            return True
        if not self.supabase:
            logger.error("Cannot qualify sustained engine warning without durable event history")
            return False
        now = datetime.now(timezone.utc)
        try:
            event_time = datetime.fromisoformat(str(created_at).replace("Z", "+00:00")) if created_at else now
            if event_time.tzinfo is None:
                event_time = event_time.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            event_time = now
        try:
            cutoff = (event_time - timedelta(minutes=30)).isoformat()
            result = (
                self.supabase.table("events")
                .select("id,payload,created_at")
                .eq("event_type", "engine_alert")
                .eq("source_service", source)
                .gte("created_at", cutoff)
                .lte("created_at", event_time.isoformat())
                .order("created_at", desc=True)
                .limit(100)
                .execute()
            )
            matching_ids = set()
            for row in result.data or []:
                row_payload = row.get("payload")
                if isinstance(row_payload, str):
                    try:
                        row_payload = json.loads(row_payload)
                    except json.JSONDecodeError:
                        continue
                if (
                    isinstance(row_payload, dict)
                    and row_payload.get("status") == "warning"
                    and str(row_payload.get("engine") or "").strip().lower() == engine.strip().lower()
                    and row.get("id") is not None
                ):
                    matching_ids.add(str(row["id"]))
            if event_id is not None:
                matching_ids.add(str(event_id))
        except Exception:
            logger.exception("Unable to evaluate sustained engine warning window")
            return False

        if len(matching_ids) < 3:
            logger.info(
                "Director sustained-warning threshold not met engine=%s source=%s count=%d required=3 window=30m",
                engine, source, len(matching_ids),
            )
            return True

        bucket = int(event_time.timestamp()) // 1800
        qualified = dict(payload)
        qualified["message"] = "Repeated warning-level degradation observed across at least three events within 30 minutes."
        qualified["incident_id"] = f"sustained-warning:{engine.strip().lower()}:{str(source).strip().lower()}:{bucket}"
        logger.warning(
            "Director sustained degradation qualified engine=%s source=%s observations=%d window=30m",
            engine, source, len(matching_ids),
        )
        return self._handle_critical_alert(
            qualified, event_id=event_id, source=source, created_at=created_at,
            allow_sustained_warning=True,
        )

    def _handle_critical_alert(
        self,
        payload: Dict[str, Any],
        *,
        event_id: Any = None,
        source: str = "unknown",
        created_at: Any = None,
        allow_sustained_warning: bool = False,
    ) -> bool:
        """Hand a critical or qualified sustained warning to Director's durable incident workflow.

        Cooldown applies only to notifications. It must never suppress mission
        admission or prevent a failed intake from being retried.
        """
        try:
            from services.director.incident_response import (
                dispatch_engine_alert_investigation,
                normalize_engine_alert,
            )
            normalize_engine_alert(
                payload=payload,
                event_id=event_id,
                source=source,
                created_at=created_at,
                allow_sustained_warning=allow_sustained_warning,
            )
        except ValueError as exc:
            # Malformed/untrusted event: reject and acknowledge rather than
            # allowing a poison event to block the durable inbox forever.
            logger.warning("Rejecting malformed critical engine alert: %s", exc)
            return True
        except Exception:
            logger.exception("Critical engine alert validation failed")
            return False

        try:
            result = asyncio.run(
                dispatch_engine_alert_investigation(
                    payload=payload,
                    event_id=event_id,
                    source=source,
                    created_at=created_at,
                    allow_sustained_warning=allow_sustained_warning,
                )
            )
        except Exception:
            logger.exception("Director incident investigation intake failed")
            return False

        if not isinstance(result, dict) or result.get("accepted") is not True:
            logger.warning("Director incident investigation was not durably accepted")
            return False

        incident = result.get("incident") or {}
        engine = str(incident.get("engine") or "unknown")
        log = logger.warning if allow_sustained_warning else logger.critical
        log(
            "Director incident investigation accepted incident_id=%s mission_id=%s engine=%s specialists=%s sustained_warning=%s",
            incident.get("incident_id"),
            result.get("mission_id"),
            engine,
            result.get("specialists_dispatched", 0),
            allow_sustained_warning,
        )

        # Sustained warnings do not generate a critical-page notification.
        if allow_sustained_warning:
            return True

        # Notification throttling is deliberately downstream of durable intake.
        now = time.monotonic()
        last_alert = self._last_alert_time.get(engine, 0)
        if now - last_alert >= self.CRITICAL_ALERT_COOLDOWN:
            self._last_alert_time[engine] = now
            try:
                from services.email_service import email_service
                email_service.send_telegram(
                    f"🚨 <b>CRITICAL INCIDENT — DIRECTOR INVESTIGATING</b>\n"
                    f"Engine: {engine}\n"
                    f"Mission: {result.get('mission_id')}\n"
                    f"<i>{datetime.now(timezone.utc).strftime('%H:%M UTC')}</i>"
                )
            except Exception:
                logger.debug("Critical incident notification unavailable", exc_info=True)
        return True

    def _handle_trend(self, payload: Dict[str, Any]) -> None:
        """Trend detected — feed to ConditionEngine."""
        topic = payload.get("topic", "")
        logger.info(f"📈 Trend: {topic}")

        # Publish for ConditionEngine to analyze
        self.shared_bus.publish("trend_analysis_request", {
            "topic": topic,
            "source": payload.get("source", "unknown"),
        })

    def _handle_task_failure(self, payload: Dict[str, Any]) -> None:
        """Task failed — track and escalate."""
        task_desc = payload.get("description", "unknown task")
        key = f"task:{task_desc}"
        self._failure_counts[key] += 1
        count = self._failure_counts[key]

        logger.warning(f"❌ Task failure #{count}: {task_desc}")

        if count >= self.FAILURE_THRESHOLD:
            self.shared_bus.publish("engine_alert", {
                "engine": "director",
                "status": "degraded",
                "message": f"Task '{task_desc}' failed {count} times",
            })
            self._failure_counts[key] = 0

    def _handle_content_failure(self, payload: Dict[str, Any]) -> None:
        """Content generation failed — track and escalate."""
        brand = payload.get("brand", "unknown")
        key = f"content:{brand}"
        self._failure_counts[key] += 1
        count = self._failure_counts[key]

        logger.warning(f"📝 Content failure #{count} for {brand}")

        if count >= self.FAILURE_THRESHOLD:
            self.shared_bus.publish("engine_alert", {
                "engine": "content_engine",
                "status": "degraded",
                "message": f"Content generation failed {count} times for {brand}",
            })
            self._failure_counts[key] = 0

    def _handle_post_published(self, payload: Dict[str, Any]) -> None:
        """Post published — track for engagement."""
        topic = payload.get("topic", "")
        brand = payload.get("brand", "")
        logger.info(f"✅ Post published: {topic} for {brand}")

        # Publish for engagement tracking
        self.shared_bus.publish("engagement_tracking_request", {
            "brand": brand,
            "topic": topic,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })

    def _handle_heal_command(self, payload: Dict[str, Any]) -> bool:
        """Observe heal requests only; the canonical consumer executes them.

        The legacy EventConsumer must not instantiate GuardianRecovery or call
        a recovery executor directly. Doing so would duplicate the governed
        Action Kernel transaction created by HealCommandConsumer and bypass
        its operator approval. This handler is deliberately advisory.
        """
        action = payload.get("action") or payload.get("recommended_action")
        target = payload.get("engine") or payload.get("service") or payload.get("target")
        if not action or not target:
            logger.warning("Ignoring malformed heal_command: action/target required")
            return True
        logger.info(
            "heal_command observed by legacy consumer (advisory only): action=%s target=%s; "
            "canonical HealCommandConsumer owns governed execution",
            action,
            target,
        )
        return True

    def _handle_heartbeat(self, payload: Dict[str, Any]) -> None:
        """Service heartbeat — track uptime."""
        service = payload.get("service", "")
        logger.debug(f"💓 Heartbeat: {service}")

    def _check_correlations(self) -> None:
        """Correlate recent events to find patterns."""
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(seconds=self.CORRELATION_WINDOW)

        # Filter recent events
        with self._recent_events_lock:
            event_snapshot = list(self._recent_events)
        recent = [
            e for e in event_snapshot
            if e["timestamp"] >= cutoff
        ]

        if not recent:
            return

        # Check: Multiple engine_alerts in short time
        critical_alerts = [
            e for e in recent
            if e["event_name"] == "engine_alert" and e["payload"].get("status") == "critical"
        ]

        if len(critical_alerts) >= 3:
            engines = [e["payload"].get("engine", "") for e in critical_alerts]
            logger.critical(f"🚨 CORRELATION: Multiple critical alerts: {engines}")
            self.shared_bus.publish("engine_alert", {
                "engine": "system",
                "status": "critical",
                "message": f"{len(critical_alerts)} critical alerts in {self.CORRELATION_WINDOW}s",
            })

    def _check_rate_limits(self) -> None:
        """Check for event flooding."""
        now = time.monotonic()
        window_elapsed = now - self._event_window_start

        if window_elapsed >= 60:
            # Reset window
            flooded_services = [
                service for service, count in self._event_counts.items()
                if count > self.EVENT_FLOOD_THRESHOLD
            ]

            for service in flooded_services:
                logger.warning(f"🌊 Event flood detected from {service}: {self._event_counts[service]} events/min")
                self.shared_bus.publish("engine_alert", {
                    "engine": service,
                    "status": "degraded",
                    "message": f"Event flood: {self._event_counts[service]} events in 60s",
                })

            self._event_counts.clear()
            self._event_window_start = now

    def _claim_event(self, event_id: Any) -> bool:
        """Atomically claim an unclaimed or expired-lease event."""
        try:
            now = datetime.now(timezone.utc)
            cutoff = (now - timedelta(minutes=5)).isoformat()
            result = self.supabase.table("events").update({
                "claimed_by": self._consumer_id,
                "claimed_at": now.isoformat(),
            }).eq("id", event_id).eq("processed", False).or_(
                f"claimed_at.is.null,claimed_at.lt.{cutoff}"
            ).select("id").execute()
            return bool(result.data)
        except Exception as exc:
            logger.warning("Event claim failed id=%s: %s", event_id, exc)
            return False

    def _mark_processed(self, event_id: Any) -> None:
        """Mark the canonical events-table record as processed."""
        try:
            self.supabase.table("events") \
                .update({"processed": True, "processed_at": datetime.now(timezone.utc).isoformat(), "claimed_by": self._consumer_id}) \
                .eq("id", event_id) \
                .eq("claimed_by", self._consumer_id) \
                .execute()
        except Exception as exc:
            logger.warning("Event acknowledgement failed id=%s: %s", event_id, exc)

    def get_status(self) -> Dict[str, Any]:
        return {
            "running": self._running,
            "failure_counts": dict(self._failure_counts),
            "events_in_window": len(self._recent_events),
            "event_rate": sum(self._event_counts.values()),
        }


# ═══════════════════════════════════════════════════════════════════
# SINGLETON
# ═══════════════════════════════════════════════════════════════════

_event_consumer: Optional[EventConsumer] = None


def init_event_consumer(shared_bus=None, supabase_client=None) -> EventConsumer:
    global _event_consumer
    _event_consumer = EventConsumer(
        shared_bus=shared_bus,
        supabase_client=supabase_client,
    )
    _event_consumer.start()
    return _event_consumer


def get_event_consumer() -> Optional[EventConsumer]:
    return _event_consumer


__all__ = ["EventConsumer", "init_event_consumer", "get_event_consumer"]