"""
EscalationConsumer — converts OODA escalation_request events into operator tasks.

OODA publishes escalation_request when it detects a critical condition it
cannot safely auto-remediate. The consumer creates a durable operator task,
but repeated health observations for the same unresolved condition must not
create an unbounded stream of duplicate tasks.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from core.unified_bus import UnifiedEventBus

logger = logging.getLogger("kanyoza.workforce.consumers.escalation")


class EscalationConsumer:
    DEDUPE_WINDOW_SECONDS = 30 * 60
    ACTIVE_TASK_STATUSES = ("pending", "in_progress")

    def __init__(self, bus: UnifiedEventBus, supabase_client: Any = None):
        self._bus = bus
        self._sb = supabase_client
        self._subscribed = False
        self._events_handled = 0
        self._events_failed = 0
        self._events_suppressed = 0
        self._dedupe_lock = asyncio.Lock()
        self._recent_escalations: Dict[str, float] = {}

    @staticmethod
    def _dedupe_key(workspace_id: str, engine: str, reason: str) -> str:
        normalized_reason = " ".join(reason.casefold().split())
        material = "\0".join(
            (workspace_id.strip(), engine.strip().casefold(), normalized_reason)
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    @classmethod
    def _task_id_for_escalation(cls, dedupe_key: str, now: Optional[float] = None) -> str:
        """Return a stable ID within one cooldown bucket for cross-process races."""
        timestamp = time.time() if now is None else now
        bucket = int(timestamp // cls.DEDUPE_WINDOW_SECONDS)
        digest = hashlib.sha256(f"{dedupe_key}:{bucket}".encode("utf-8")).hexdigest()
        return f"task_{digest[:20]}"

    def _find_existing_escalation(
        self,
        workspace_id: str,
        engine: str,
        reason: str,
        task_id: str,
    ) -> Optional[Dict[str, Any]]:
        """Find an unresolved matching task, including tasks created before dedupe."""
        if self._sb is None:
            return None

        active = (
            self._sb.table("operator_tasks")
            .select("id")
            .eq("workspace_id", workspace_id)
            .eq("kind", "operator_escalation")
            .in_("status", list(self.ACTIVE_TASK_STATUSES))
            .contains("context", {"engine": engine, "reason": reason})
            .limit(1)
            .execute()
        )
        rows = getattr(active, "data", None) or []
        if rows:
            return rows[0]

        # A deterministic ID is a second guard for concurrent consumers that
        # both observe an empty active-task query in the same cooldown bucket.
        same_bucket = (
            self._sb.table("operator_tasks")
            .select("id")
            .eq("id", task_id)
            .limit(1)
            .execute()
        )
        rows = getattr(same_bucket, "data", None) or []
        return rows[0] if rows else None

    @staticmethod
    def _is_duplicate_insert_error(exc: Exception) -> bool:
        if getattr(exc, "code", None) == "23505":
            return True
        message = str(exc).casefold()
        return "duplicate key" in message or "unique constraint" in message

    def _is_recent(self, dedupe_key: str, now: float) -> bool:
        cutoff = now - self.DEDUPE_WINDOW_SECONDS
        for key, seen_at in list(self._recent_escalations.items()):
            if seen_at <= cutoff:
                self._recent_escalations.pop(key, None)
        return dedupe_key in self._recent_escalations

    async def start(self) -> None:
        if self._subscribed:
            return
        try:
            await self._bus.subscribe("escalation_request", self._on_escalation)
            self._subscribed = True
            logger.info("EscalationConsumer started")
        except Exception as exc:
            logger.error("EscalationConsumer subscribe failed: %s", exc)

    async def _on_escalation(
        self,
        event: Any = None,
        payload: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> None:
        try:
            raw = payload if isinstance(payload, dict) else (event if isinstance(event, dict) else {})
            nested = raw.get("payload") if isinstance(raw, dict) else None
            # UnifiedEventBus supplies an envelope with the domain payload nested
            # under "payload". Merge it over the envelope so engine and reason
            # are preserved while correlation/workspace metadata remains available.
            data = {**raw, **nested} if isinstance(nested, dict) else raw
            if not data:
                return

            engine = str(data.get("engine") or "unknown").strip() or "unknown"
            reason = str(data.get("reason") or "").strip()
            if not reason:
                reason = f"{engine} reported a condition requiring human review"
            workspace_id = str(data.get("workspace_id") or "platform").strip() or "platform"
            correlation_id = str(data.get("correlation_id") or uuid.uuid4().hex)

            dedupe_key = self._dedupe_key(workspace_id, engine, reason)
            task_id = self._task_id_for_escalation(dedupe_key)
            task = {
                "id": task_id,
                "kind": "operator_escalation",
                "title": f"Escalation: {engine} requires operator attention",
                "description": reason,
                "severity": "high",
                "status": "pending",
                "workspace_id": workspace_id,
                "correlation_id": correlation_id,
                "source": "autonomous_loop",
                "context": {**data, "escalation_dedupe_key": dedupe_key},
                "created_at": datetime.now(timezone.utc).isoformat(),
            }

            suppressed = False
            async with self._dedupe_lock:
                monotonic_now = time.monotonic()
                if self._is_recent(dedupe_key, monotonic_now):
                    suppressed = True
                else:
                    existing = None
                    if self._sb is not None:
                        try:
                            existing = await asyncio.to_thread(
                                self._find_existing_escalation,
                                workspace_id,
                                engine,
                                reason,
                                task_id,
                            )
                        except Exception as exc:
                            # Preserve the existing alert path if the read-only
                            # dedupe lookup is unavailable; the local cooldown
                            # still prevents repeated events in this process.
                            logger.warning(
                                "Escalation dedupe lookup failed; using local cooldown: %s",
                                exc,
                            )

                    if existing:
                        self._recent_escalations[dedupe_key] = monotonic_now
                        suppressed = True
                    else:
                        if self._sb is not None:
                            try:
                                await asyncio.to_thread(
                                    lambda: self._sb.table("operator_tasks").insert(task).execute()
                                )
                            except Exception as exc:
                                if self._is_duplicate_insert_error(exc):
                                    try:
                                        existing = await asyncio.to_thread(
                                            self._find_existing_escalation,
                                            workspace_id,
                                            engine,
                                            reason,
                                            task_id,
                                        )
                                    except Exception:
                                        existing = None
                                    if existing:
                                        suppressed = True
                                if not suppressed:
                                    # Match prior behavior: keep the realtime
                                    # operator alert available if persistence fails.
                                    logger.warning("Escalation persist failed: %s", exc)

                        self._recent_escalations[dedupe_key] = monotonic_now

            if suppressed:
                self._events_suppressed += 1
                logger.info(
                    "escalation_request suppressed duplicate: engine=%s workspace=%s",
                    engine,
                    workspace_id,
                )
                return

            self._events_handled += 1
            logger.warning(
                "escalation_request created operator task: engine=%s task=%s",
                engine,
                task["id"],
            )

            # Also publish on the bus so any real-time UI can pick it up.
            try:
                await self._bus.publish(
                    "operator.task.created",
                    {
                        "task_id": task["id"],
                        "title": task["title"],
                        "severity": task["severity"],
                        "workspace_id": workspace_id,
                        "engine": engine,
                        "correlation_id": correlation_id,
                    },
                    source="escalation_consumer",
                    correlation_id=correlation_id,
                )
            except Exception:
                pass
        except Exception as exc:
            self._events_failed += 1
            logger.exception("escalation handling failed: %s", exc)

    def get_status(self) -> Dict[str, Any]:
        return {
            "consumer": "escalation",
            "subscribed": self._subscribed,
            "events_handled": self._events_handled,
            "events_suppressed": self._events_suppressed,
            "events_failed": self._events_failed,
        }
