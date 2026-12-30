"""
Sprint 3 — Durable publish outbox.

Intent is stored first; a drainer executes Graph/plugin publish.
In-memory store always works; Supabase table publish_outbox used when client set.

Receipt contract (v2):
  - `published` requires a concrete `platform_post_id`. A result claiming
    success without a post ID is downgraded to `uncertain`, never `published`.
  - Every claimed item records `page_id` and `account_id` (never the token)
    so reconciliation and audit can address the correct provider object.
  - Timeouts and transport errors remain `uncertain`, never `failed`, because
    the provider may have accepted the request before the response was lost.
"""

from __future__ import annotations

import asyncio
import logging
import random
import threading
import uuid
import base64
import hashlib
import json
import re
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Mapping, Optional

logger = logging.getLogger("kanyoza.core.publish_outbox")


@dataclass
class OutboxItem:
    id: str
    workspace_id: str
    decision_id: str
    correlation_id: str
    idempotency_key: str = ""
    automation_job_id: Optional[str] = None
    brand_id: Optional[str] = None
    platform: str = "facebook"
    caption: Optional[str] = None
    topic: Optional[str] = None
    risk_level: str = "low"
    payload: Dict[str, Any] = field(default_factory=dict)
    status: str = "pending"  # pending|processing|published|failed|dead|uncertain
    attempts: int = 0
    max_attempts: int = 5
    last_error: Optional[str] = None
    platform_post_id: Optional[str] = None
    available_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    published_at: Optional[datetime] = None
    locked_until: Optional[datetime] = None
    locked_by: Optional[str] = None
    reconciliation_attempts: int = 0
    last_reconciled_at: Optional[datetime] = None
    reconciliation_error: Optional[str] = None
    consecutive_not_found: int = 0

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        for k in ("available_at", "created_at", "updated_at", "published_at", "last_reconciled_at"):
            if d.get(k) is not None and hasattr(d[k], "isoformat"):
                d[k] = d[k].isoformat()
        return d


class PublishOutbox:
    # An empty claim is the common case and each one is an RPC round trip.
    # New work wakes the drainer instead of waiting for the next poll, so a
    # longer idle interval costs no latency for a fresh enqueue.
    IDLE_DRAIN_MIN_SECONDS = 5.0
    IDLE_DRAIN_MAX_SECONDS = 15.0
    DRAIN_JITTER_RATIO = 0.15

    def __init__(self, supabase_client=None) -> None:
        self._db = supabase_client
        self._lock = threading.RLock()
        self._mem: Dict[str, OutboxItem] = {}
        self._drainer_task: Optional[asyncio.Task] = None
        self._running = False
        self._container = None
        self._wake_event: Optional[asyncio.Event] = None
        self._drainer_loop: Optional[asyncio.AbstractEventLoop] = None
        self._drain_jitter_ratio = self.DRAIN_JITTER_RATIO

    def set_supabase(self, client) -> None:
        self._db = client

    @staticmethod
    def _is_production() -> bool:
        try:
            from config.settings import settings
            return bool(getattr(settings, "is_production", False))
        except Exception:
            import os
            return os.getenv("ENVIRONMENT", "development").lower() == "production"

    def set_container(self, container) -> None:
        self._container = container

    # ── Receipt helpers ───────────────────────────────────────────────

    @staticmethod
    def _extract_receipt(result: Any) -> Dict[str, Any]:
        """Normalize a pipeline result into the fields we persist.

        The pipeline (canonical_pipeline) is expected to surface:
            status: "ok" | "error" | "uncertain"
            platform_post_id: str | None
            page_id: str | None
            account_id: str | None
            mode: str | None
            error: Any

        Legacy callers may only return `ok`/`platform_post_id`. We accept both.
        """
        if not isinstance(result, dict):
            return {
                "status": "error",
                "platform_post_id": None,
                "page_id": None,
                "account_id": None,
                "mode": None,
                "error": f"Unrecognized result type: {type(result).__name__}",
            }

        # ActionKernel returns provider details inside ActionResult.output;
        # legacy orchestration returned them at the top level. Normalize both
        # shapes at this compatibility boundary.
        output = result.get("output") if isinstance(result.get("output"), dict) else {}
        merged = {**output, **result}

        status = merged.get("status")
        if status is None:
            # Legacy: `ok` boolean only
            status = "ok" if merged.get("ok") else "error"
        elif status == "succeeded":
            status = "ok"

        # A "succeeded" status without a post ID must never reach the outbox
        # as success. Downgrade honestly.
        post_id = (
            merged.get("platform_post_id")
            or merged.get("provider_object_id")
            or merged.get("post_id")
        )
        if status == "ok" and not post_id:
            status = "uncertain"
            if not merged.get("error"):
                merged["error"] = "Publish reported success without a post ID"

        return {
            "status": status,
            "platform_post_id": post_id,
            "page_id": merged.get("page_id"),
            "account_id": merged.get("account_id"),
            "mode": merged.get("mode"),
            "error": merged.get("error"),
            "reconciliation_required": bool(merged.get("reconciliation_required")) or status == "uncertain",
        }

    # ── Enqueue ───────────────────────────────────────────────────────

    def enqueue(
        self,
        *,
        workspace_id: str,
        decision_id: str,
        automation_job_id: Optional[str] = None,
        correlation_id: str,
        brand_id: Optional[str] = None,
        platform: str = "facebook",
        caption: Optional[str] = None,
        topic: Optional[str] = None,
        risk_level: str = "low",
        payload: Optional[Dict[str, Any]] = None,
        delay_seconds: float = 0,
        idempotency_key: Optional[str] = None,
    ) -> OutboxItem:
        workspace_id = (workspace_id or "").strip()
        if not workspace_id:
            raise ValueError("workspace_id is required")
        platform = (platform or "facebook").strip().lower()
        # One logical decision must map to one durable external side-effect intent.
        # This key remains stable across process restarts and queue retries.
        idem_material = "|".join([workspace_id, decision_id or "", platform, brand_id or ""])
        idempotency_key = idempotency_key or ("pub_" + hashlib.sha256(idem_material.encode("utf-8")).hexdigest())
        with self._lock:
            existing = next((x for x in self._mem.values() if x.workspace_id == workspace_id and x.idempotency_key == idempotency_key), None)
        if existing is not None:
            return existing
        # The primary key must remain globally unique even when the same caller
        # supplied idempotency key is legitimately reused in another workspace.
        stable_id = hashlib.sha256(
            f"{workspace_id}|{idempotency_key}".encode("utf-8")
        ).hexdigest()[:24]
        item = OutboxItem(
            id="obx_" + stable_id,
            workspace_id=workspace_id,
            idempotency_key=idempotency_key,
            decision_id=decision_id,
            automation_job_id=automation_job_id,
            correlation_id=correlation_id or uuid.uuid4().hex,
            brand_id=brand_id,
            platform=platform,
            caption=caption,
            topic=topic,
            risk_level=risk_level,
            payload=payload or {},
            available_at=datetime.now(timezone.utc) + timedelta(seconds=delay_seconds),
        )
        # Production must have durable persistence. Falling back to process memory
        # would make a successful enqueue disappear on restart.
        if self._is_production() and self._db is None:
            raise RuntimeError("Durable publish outbox unavailable: persistence is not configured")
        self._save(item)
        logger.info(
            "Outbox enqueued id=%s ws=%s decision=%s",
            item.id, item.workspace_id, item.decision_id,
        )
        return item

    def _save(self, item: OutboxItem) -> None:
        item.updated_at = datetime.now(timezone.utc)
        with self._lock:
            self._mem[item.id] = item
        if not self._db:
            self._signal_if_claimable(item)
            return
        try:
            row = {
                "id": item.id,
                "workspace_id": item.workspace_id,
                "idempotency_key": item.idempotency_key,
                "brand_id": item.brand_id,
                "platform": item.platform,
                "decision_id": item.decision_id,
                "automation_job_id": item.automation_job_id,
                "correlation_id": item.correlation_id,
                "caption": item.caption,
                "topic": item.topic,
                "risk_level": item.risk_level,
                "payload": item.payload,
                "status": item.status,
                "attempts": item.attempts,
                "max_attempts": item.max_attempts,
                "last_error": item.last_error,
                "platform_post_id": item.platform_post_id,
                "available_at": item.available_at.isoformat(),
                "created_at": item.created_at.isoformat(),
                "updated_at": item.updated_at.isoformat(),
                "published_at": item.published_at.isoformat() if item.published_at else None,
                "locked_until": item.locked_until.isoformat() if item.locked_until else None,
                "locked_by": item.locked_by,
                "reconciliation_attempts": item.reconciliation_attempts,
                "last_reconciled_at": item.last_reconciled_at.isoformat() if item.last_reconciled_at else None,
                "reconciliation_error": item.reconciliation_error,
            }
            self._db.table("publish_outbox").upsert(row).execute()
        except Exception as exc:
            if self._is_production():
                raise RuntimeError(f"Durable publish outbox persistence failed: {exc}") from exc
            # Development keeps the memory claim fallback, so the item is still
            # claimable even though the row did not land.
            logger.debug("outbox db save soft: %s", exc)
        # Deliberately last: a wake raised before the upsert let the drainer run
        # the claim RPC against a row that did not exist yet, find nothing and
        # go back to sleep - while the successful upsert raised no second wake,
        # so a fresh intent waited out the whole idle delay. By now the row is
        # durable, or the caller has been told persistence failed.
        self._signal_if_claimable(item)

    def _signal_if_claimable(self, item: OutboxItem) -> None:
        """Wake a sleeping drainer only when the saved row is claimable work."""
        if item.status != "pending" or item.attempts >= item.max_attempts:
            return
        self._signal_drainer()

    def list_for_workspace(self, workspace_id: str, limit: int = 50) -> List[OutboxItem]:
        """Tenant-scoped listing only."""
        with self._lock:
            rows = [i for i in self._mem.values() if i.workspace_id == workspace_id]
        rows.sort(key=lambda x: x.created_at, reverse=True)
        return rows[:limit]

    def get(self, item_id: str, workspace_id: Optional[str] = None) -> Optional[OutboxItem]:
        with self._lock:
            item = self._mem.get(item_id)
        if item is None and self._db:
            try:
                res = self._db.table("publish_outbox").select("*").eq("id", item_id).maybe_single().execute()
                if res and res.data:
                    item = self._from_row(res.data)
                    with self._lock:
                        self._mem[item.id] = item
            except Exception:
                pass
        if item and workspace_id and item.workspace_id != workspace_id:
            return None  # isolation
        return item

    def _from_row(self, row: dict) -> OutboxItem:
        def parse(k):
            v = row.get(k)
            if isinstance(v, str):
                try:
                    return datetime.fromisoformat(v.replace("Z", "+00:00"))
                except Exception:
                    return datetime.now(timezone.utc)
            return v or datetime.now(timezone.utc)

        return OutboxItem(
            id=row["id"],
            workspace_id=row["workspace_id"],
            idempotency_key=row.get("idempotency_key") or ("pub_" + hashlib.sha256("|".join([row["workspace_id"], row.get("decision_id") or "", row.get("platform") or "facebook", row.get("brand_id") or ""]).encode("utf-8")).hexdigest()),
            decision_id=row["decision_id"],
            automation_job_id=row.get("automation_job_id"),
            correlation_id=row.get("correlation_id") or "",
            brand_id=row.get("brand_id"),
            platform=row.get("platform") or "facebook",
            caption=row.get("caption"),
            topic=row.get("topic"),
            risk_level=row.get("risk_level") or "low",
            payload=row.get("payload") or {},
            status=row.get("status") or "pending",
            attempts=int(row.get("attempts") or 0),
            max_attempts=int(row.get("max_attempts") or 5),
            last_error=row.get("last_error"),
            platform_post_id=row.get("platform_post_id"),
            available_at=parse("available_at"),
            created_at=parse("created_at"),
            updated_at=parse("updated_at"),
            published_at=parse("published_at") if row.get("published_at") else None,
            locked_until=parse("locked_until") if row.get("locked_until") else None,
            locked_by=row.get("locked_by"),
            reconciliation_attempts=int(row.get("reconciliation_attempts") or 0),
            last_reconciled_at=parse("last_reconciled_at") if row.get("last_reconciled_at") else None,
            reconciliation_error=row.get("reconciliation_error"),
            consecutive_not_found=int(row.get("consecutive_not_found") or 0),
        )

    def claim_batch(self, limit: int = 10) -> List[OutboxItem]:
        """Atomically claim work from durable storage when configured.

        Production never claims from process memory: a restart must not lose or
        duplicate work. Local development may use the in-memory fallback.
        """
        now = datetime.now(timezone.utc)
        if self._db is not None:
            try:
                res = self._db.rpc("claim_publish_outbox", {
                    "p_limit": int(limit),
                    "p_lease_seconds": 300,
                }).execute()
                rows = res.data or []
                claimed = []
                for row in rows:
                    item = self._from_row(row)
                    with self._lock:
                        self._mem[item.id] = item
                    claimed.append(item)
                return claimed
            except Exception as exc:
                logger.error("Durable outbox claim failed: %s", exc)
                if self._is_production():
                    return []

        claimed = []
        with self._lock:
            candidates = [
                i for i in self._mem.values()
                if i.status == "pending"
                and i.attempts < i.max_attempts
                and i.available_at <= now
            ]
            candidates.sort(key=lambda x: x.available_at)
            for item in candidates[:limit]:
                item.status = "processing"
                item.attempts += 1
                item.updated_at = now
                claimed.append(item)
        for item in claimed:
            self._save(item)
        return claimed

    def _finalize_durable(self, item: OutboxItem, *, status: str, error: Optional[str] = None, post_id: Optional[str] = None) -> bool:
        """Finalize only if this worker still owns the durable lease."""
        if self._db is None:
            return True
        rpc = ("complete_publish_outbox" if status == "published" else
               "quarantine_publish_outbox" if status == "uncertain" else
               "fail_publish_outbox")
        args = {
            "p_id": item.id,
            "p_locked_by": item.locked_by,
            "p_status": status,
            "p_error": error,
            "p_platform_post_id": post_id,
            "p_retry_delay_seconds": min(300, 5 * max(1, item.attempts)),
        }
        try:
            res = self._db.rpc(rpc, args).execute()
            rows = res.data or []
            return bool(rows[0].get("updated", False)) if isinstance(rows, list) and rows and isinstance(rows[0], dict) else bool(rows)
        except Exception as exc:
            if self._is_production():
                logger.error("Durable outbox finalization failed id=%s: %s", item.id, exc)
                return False
            logger.debug("outbox durable finalization soft: %s", exc)
            return True

    def reconcile(self, item_id: str, workspace_id: str, *, resolution: str, platform_post_id: Optional[str] = None, note: str = "") -> Optional[OutboxItem]:
        """Resolve an ambiguous publish with an explicit operator decision.

        ``confirmed_not_published`` re-queues the item. ``published`` records
        the provider post id. No automatic reconciliation is attempted.
        """
        item = self.get(item_id, workspace_id=workspace_id)
        if item is None or item.status != "uncertain":
            return None
        if resolution == "confirmed_not_published":
            item.status = "pending"
            item.available_at = datetime.now(timezone.utc)
            item.last_error = note[:500] or "Operator confirmed no external side effect"
        elif resolution == "published":
            if not platform_post_id:
                raise ValueError("platform_post_id is required when resolving as published")
            item.status = "published"
            item.platform_post_id = platform_post_id
            item.published_at = datetime.now(timezone.utc)
            item.last_error = note[:500] or None
        else:
            raise ValueError("resolution must be confirmed_not_published or published")
        item.locked_until = None; item.locked_by = None
        self._save(item)
        return item

    def reconcile_with_connector(self, item_id: str, workspace_id: str, connector) -> Optional[OutboxItem]:
        """Attempt authoritative provider reconciliation for one uncertain item.

        This method deliberately refuses to infer publication from captions,
        timestamps, HTTP errors, or fuzzy searches. A provider connector must
        expose ``lookup_post`` and return a conclusive result.
        """
        item = self.get(item_id, workspace_id=workspace_id)
        if item is None or item.status != "uncertain":
            return None
        from services.external_reconciliation import ExternalReconciler
        now = datetime.now(timezone.utc)
        item.reconciliation_attempts += 1
        item.last_reconciled_at = now
        result = ExternalReconciler().reconcile(item, connector=connector)
        item.reconciliation_error = result.evidence
        if result.status == "published":
            item.status = "published"
            item.platform_post_id = result.post_id or item.platform_post_id
            item.published_at = now
            item.last_error = None
            item.consecutive_not_found = 0
        elif result.status == "not_found":
            # Providers can be eventually consistent. Require two consecutive
            # authoritative misses before allowing a retry; a single 404 must
            # never turn an ambiguous side effect into a duplicate action.
            item.consecutive_not_found += 1
            if item.consecutive_not_found >= 2:
                item.status = "pending"
                item.available_at = now + timedelta(seconds=min(300, 15 * item.consecutive_not_found))
                item.last_error = "Provider confirmed no external object after repeated lookup"
            else:
                item.status = "uncertain"
                item.last_error = "Provider returned no object once; awaiting confirmation"
        else:
            item.status = "uncertain"
        item.locked_until = None
        item.locked_by = None
        self._save(item)
        return item

    def reconcile_from_provider_event(
        self,
        *,
        platform: str,
        provider_post_id: str,
        provider_status: str,
        workspace_id: Optional[str] = None,
        evidence: str = "",
    ) -> Optional[OutboxItem]:
        """Apply an authoritative provider webhook to an uncertain outbox item.

        Webhooks are accepted only when they identify the exact provider object
        already associated with an outbox intent.  Caption/time matching is
        deliberately forbidden because it can resolve the wrong publication.
        """
        platform = (platform or "").strip().lower()
        provider_post_id = (provider_post_id or "").strip()
        status = (provider_status or "").strip().lower()
        if not platform or not provider_post_id:
            return None

        item = None
        with self._lock:
            for candidate in self._mem.values():
                if candidate.platform != platform or candidate.platform_post_id != provider_post_id:
                    continue
                if workspace_id and candidate.workspace_id != workspace_id:
                    continue
                if candidate.status in {"uncertain", "processing"}:
                    item = candidate
                    break

        if item is None and self._db is not None:
            try:
                q = self._db.table("publish_outbox").select("*").eq("platform", platform).eq("platform_post_id", provider_post_id)
                if workspace_id:
                    q = q.eq("workspace_id", workspace_id)
                res = q.order("updated_at", desc=True).limit(1).execute()
                if res and res.data:
                    candidate = self._from_row(res.data[0])
                    if candidate.status in {"uncertain", "processing"}:
                        item = candidate
                        with self._lock:
                            self._mem[item.id] = item
            except Exception as exc:
                if self._is_production():
                    logger.error("Provider webhook reconciliation lookup failed: %s", exc)
                    return None
                logger.debug("Provider webhook reconciliation lookup failed: %s", exc)

        if item is None:
            return None

        now = datetime.now(timezone.utc)
        item.reconciliation_attempts += 1
        item.last_reconciled_at = now
        item.reconciliation_error = evidence[:500] if evidence else None

        if status in {"sent", "delivered", "read", "published", "finished"}:
            item.status = "published"
            item.published_at = item.published_at or now
            item.last_error = None
            item.consecutive_not_found = 0
        elif status in {"failed", "error", "rejected"}:
            item.status = "failed"
            item.last_error = (evidence or "Provider webhook reported publication failure")[:500]
        else:
            # Unknown provider states must never be promoted to success.
            item.status = "uncertain"
            item.last_error = (evidence or f"Provider webhook status '{status}' is not terminal")[:500]

        item.locked_until = None
        item.locked_by = None
        self._save(item)
        return item

    def _finalize_scheduled_post(self, item: OutboxItem, status: str, error: Optional[str] = None) -> bool:
        """Reconcile the exact tenant-bound scheduled_posts row with the outbox outcome."""
        scheduled_post_id = (item.payload or {}).get("scheduled_post_id")
        if not scheduled_post_id:
            return True
        if not self._db:
            confirmed = False
        else:
            try:
                update = {"status": status, "outbox_id": item.id}
                if status == "published":
                    update["completed_at"] = datetime.now(timezone.utc).isoformat()
                elif error:
                    update["error"] = str(error)[:500]
                response = self._db.table("scheduled_posts").update(update).eq(
                    "id", scheduled_post_id
                ).eq(
                    "workspace_id", item.workspace_id
                ).eq(
                    "brand_id", item.brand_id
                ).or_(
                    f"outbox_id.is.null,outbox_id.eq.{item.id}"
                ).in_(
                    "status", ["processing", "outbox_pending", "director_pending", status]
                ).select("id,status,outbox_id").execute()
                rows = getattr(response, "data", None) or []
                confirmed = any(
                    isinstance(row, Mapping)
                    and str(row.get("id")) == str(scheduled_post_id)
                    and str(row.get("status")) == str(status)
                    and str(row.get("outbox_id")) == str(item.id)
                    for row in rows
                )
            except Exception as exc:
                logger.error(
                    "Scheduled post finalization failed id=%s status=%s: %s",
                    scheduled_post_id, status, exc,
                )
                confirmed = False
        item.payload = {
            **(item.payload or {}),
            "scheduled_post_finalization": {
                "status": "confirmed" if confirmed else "reconciliation_required",
                "source_row_status": status,
                **({} if confirmed else {"reason": "source_row_update_not_confirmed"}),
            },
        }
        if not confirmed:
            logger.error(
                "Scheduled post source-row finalization requires reconciliation id=%s workspace=%s brand=%s target=%s",
                scheduled_post_id, item.workspace_id, item.brand_id, status,
            )
        return confirmed

    # ── Item processing ──────────────────────────────────────────────

    def _validate_director_handoff(self, item: OutboxItem) -> None:
        """Revalidate Director mission evidence and the exact DecisionGate digest before provider execution."""
        handoff = (item.payload or {}).get("director_handoff")
        scheduled_post_id = (item.payload or {}).get("scheduled_post_id")
        if handoff is None:
            if scheduled_post_id is not None:
                raise RuntimeError("Director scheduled-post outbox is missing its handoff evidence")
            return
        if not isinstance(handoff, Mapping):
            raise RuntimeError("Director outbox handoff evidence is malformed")
        action_parameters = handoff.get("action_parameters")
        evidence = handoff.get("knowledge_evidence")
        source_record = handoff.get("source_record")
        if scheduled_post_id is not None:
            if (
                not isinstance(source_record, Mapping)
                or set(source_record) != {"type", "id", "caption", "scheduled_for"}
                or source_record.get("type") != "scheduled_post"
                or str(source_record.get("id") or "") != str(scheduled_post_id)
                or not isinstance(source_record.get("caption"), str)
                or not source_record.get("caption").strip()
                or not isinstance(source_record.get("scheduled_for"), str)
                or not str(handoff.get("source_request_id") or "").strip()
                or not isinstance(action_parameters, Mapping)
                or action_parameters.get("scheduled_post_id") != scheduled_post_id
            ):
                raise RuntimeError("Director outbox scheduled-post source identity is incomplete")
            source_record_digest = hashlib.sha256(json.dumps(
                dict(source_record), sort_keys=True, separators=(",", ":"), ensure_ascii=False,
            ).encode("utf-8")).hexdigest()
            if action_parameters.get("scheduled_post_source_sha256") != source_record_digest:
                raise RuntimeError("Director outbox scheduled-post source fingerprint mismatch")
            if self._db is None:
                raise RuntimeError("Director outbox scheduled-post source storage is unavailable")
            try:
                source_response = self._db.table("scheduled_posts").select(
                    "id,workspace_id,brand_id,caption,scheduled_for,status,outbox_id,"
                    "director_request_id,director_automation_job_id"
                ).eq("id", str(scheduled_post_id)).eq(
                    "workspace_id", item.workspace_id
                ).eq("brand_id", item.brand_id).eq(
                    "status", "director_pending"
                ).eq("director_request_id", str(handoff.get("source_request_id"))).eq(
                    "director_automation_job_id", str(item.automation_job_id or "")
                ).limit(2).execute()
                source_rows = getattr(source_response, "data", None) or []
                if isinstance(source_rows, Mapping):
                    source_rows = [source_rows]
                if len(source_rows) != 1:
                    raise RuntimeError("Director outbox scheduled-post source row is not pending for this mission")
                source_row = source_rows[0]
                source_time = datetime.fromisoformat(
                    str(source_record["scheduled_for"]).replace("Z", "+00:00")
                )
                stored_time = datetime.fromisoformat(
                    str(source_row.get("scheduled_for") or "").replace("Z", "+00:00")
                )
                if source_time.tzinfo is None or stored_time.tzinfo is None:
                    raise ValueError("timezone_required")
                if (
                    source_row.get("id") != scheduled_post_id
                    or source_row.get("workspace_id") != item.workspace_id
                    or str(source_row.get("brand_id")) != str(item.brand_id)
                    or source_row.get("caption") != source_record.get("caption")
                    or stored_time.astimezone(timezone.utc) != source_time.astimezone(timezone.utc)
                    or source_row.get("director_request_id") != handoff.get("source_request_id")
                    or source_row.get("director_automation_job_id") != item.automation_job_id
                    or source_row.get("outbox_id") not in (None, "", item.id)
                ):
                    raise RuntimeError("Director outbox scheduled-post source identity changed")
            except Exception as exc:
                if isinstance(exc, RuntimeError):
                    raise
                raise RuntimeError("Director outbox scheduled-post source verification failed") from exc
        elif source_record is not None:
            raise RuntimeError("Director outbox source record has no scheduled_post_id")
        if (not isinstance(action_parameters, Mapping) or not isinstance(evidence, list) or not evidence
            or handoff.get("trigger_source") not in {"manual", "scheduled"}
            or not re.fullmatch(r"[0-9a-f]{64}", str(handoff.get("plan_fingerprint") or ""))
            or not str(handoff.get("mission_id") or "").strip()
            or not str(handoff.get("workspace_plan_id") or "").strip()
            or not str(handoff.get("draft_task_id") or "").strip()
            or not str(handoff.get("knowledge_task_id") or "").strip()
            or not str(handoff.get("director_agent_id") or "").strip()):
            raise RuntimeError("Director outbox handoff evidence is incomplete")
        try:
            caption_digest = hashlib.sha256(str(item.caption or "").strip().encode("utf-8")).hexdigest()
            refs = [str(row.get("ref") or "") for row in evidence if isinstance(row, Mapping)]
            if len(refs) != len(evidence) or not refs or any(not ref.startswith("kdo-kb:") for ref in refs):
                raise RuntimeError("Director outbox Knowledge Base evidence is not trusted")
            if (handoff.get("caption_sha256") != caption_digest
                or action_parameters.get("caption_sha256") != caption_digest
                or action_parameters.get("workspace_id") != item.workspace_id
                or action_parameters.get("mission_id") != handoff.get("mission_id")
                or action_parameters.get("brand_id") != item.brand_id
                or action_parameters.get("platform") != item.platform
                or action_parameters.get("topic") != item.topic
                or action_parameters.get("trigger_source") != handoff.get("trigger_source")
                or action_parameters.get("idempotency_key") != item.idempotency_key
                or action_parameters.get("knowledge_refs") != refs
                or action_parameters.get("correlation_id") != item.correlation_id):
                raise RuntimeError("Director outbox payload no longer matches its admitted action digest")
            from core.decision_gate import DecisionSource, decision_gate
            from core.publish_authorization import assert_publish_allowed
            from services.publish_orchestration import build_publish_authorization_parameters
            decision = assert_publish_allowed(item.decision_id, item.workspace_id, strict=True)
            metadata = getattr(decision, "metadata", None)
            metadata = metadata if isinstance(metadata, Mapping) else {}

            # The Action Kernel recomputes its authorization digest from the
            # canonical publish payload at execution time. Reconstruct that
            # identical payload from the durable outbox row and require the
            # persisted handoff to match it. A decision bound to the handoff
            # evidence alone cannot authorize the kernel's publish intent.
            persisted_decision_parameters = handoff.get("decision_parameters")
            if not isinstance(persisted_decision_parameters, Mapping):
                raise RuntimeError("Director outbox handoff is missing its canonical decision parameters")
            image_bytes = None
            encoded_image = (item.payload or {}).get("image_bytes_b64")
            if encoded_image:
                try:
                    image_bytes = base64.b64decode(encoded_image)
                except Exception as exc:
                    raise RuntimeError("Director outbox media payload is invalid") from exc
            canonical_parameters = build_publish_authorization_parameters(
                brand_id=item.brand_id,
                platform=item.platform,
                topic=item.topic or "",
                caption=item.caption or "",
                decision_id=item.decision_id,
                scheduled_post_id=(item.payload or {}).get("scheduled_post_id"),
                automation_job_id=item.automation_job_id,
                image_url=(item.payload or {}).get("media_url"),
                image_bytes=image_bytes,
                dry_run=False,
                container=None,
            )
            persisted_without_decision = dict(persisted_decision_parameters)
            canonical_without_decision = dict(canonical_parameters)
            persisted_without_decision.pop("decision_id", None)
            canonical_without_decision.pop("decision_id", None)
            if persisted_without_decision != canonical_without_decision:
                raise RuntimeError("Director outbox payload no longer matches its admitted action digest")
            expected_digest = decision_gate.canonical_parameter_digest(canonical_parameters)
            decision_source = getattr(getattr(decision, "source", None), "value", getattr(decision, "source", None))
            if (decision_source != DecisionSource.DIRECTOR_AUTO.value
                or decision.action_name != "publish" or decision.approved is not True
                or decision.correlation_id != item.correlation_id
                or metadata.get("action_parameter_digest") != expected_digest
                or metadata.get("trigger_source") != handoff.get("trigger_source")
                or metadata.get("brand_id") != item.brand_id
                or metadata.get("platform") != item.platform
                or metadata.get("bounded_auto_authorization") is not True):
                raise RuntimeError("Director outbox DecisionGate record is not bound to this exact publish intent")
        except Exception as exc:
            if isinstance(exc, RuntimeError):
                raise
            raise RuntimeError("Director outbox DecisionGate verification failed") from exc

    def _job_service(self):
        from services.job_service import JobService
        return JobService(supabase_client=self._db)

    @staticmethod
    def _job_receipt(item: OutboxItem) -> Dict[str, Any]:
        """Describe the durable receipt for this item's publication.

        This is an identifier for the publish_outbox row, not evidence:
        ``JobService`` re-reads the row and refuses the transition when the
        durable record does not agree.
        """
        return {
            "outbox_id": item.id,
            "status": item.status,
            "platform_post_id": item.platform_post_id,
            "workspace_id": item.workspace_id,
            "brand_id": item.brand_id,
            "idempotency_key": item.idempotency_key,
            "automation_job_id": item.automation_job_id,
        }

    async def _resolve_automation_job(self, js, item: OutboxItem):
        """Resolve the item's job by either durable identity inside its tenant."""
        if not item.automation_job_id:
            return None
        resolution = await js.resolve_job_identity(
            item.automation_job_id,
            workspace_id=item.workspace_id,
            brand_id=item.brand_id,
        )
        if resolution.job is None:
            logger.error(
                "Outbox job identity unresolved item=%s job_ref=%s reason=%s",
                item.id, item.automation_job_id, resolution.reason,
            )
        return resolution.job

    async def _reconcile_published_job(self, item: OutboxItem, result: Any) -> None:
        """Close the item's job as PUBLISHED from the durable publish receipt."""
        try:
            js = self._job_service()
            job = await self._resolve_automation_job(js, item)
            if job is None:
                return
            await js.mark_published(
                job,
                post_id=item.platform_post_id,
                result=result,
                outbox_receipt=self._job_receipt(item),
            )
        except Exception as exc:
            logger.error(
                "Outbox job publish reconciliation failed item=%s job=%s: %s",
                item.id, item.automation_job_id, exc,
            )

    async def _reconcile_failed_job(
        self,
        item: OutboxItem,
        *,
        error: str,
        error_code: str,
        retryable: bool,
        log_label: str,
    ) -> None:
        """Record a non-publication outcome on the item's job.

        A DELEGATED job is left untouched on purpose: it has no transition to
        RETRY_PENDING, and nothing here may infer that the delegated slot is
        terminal without an explicit reconciliation decision.
        """
        try:
            from models.automation_job import JobStatus

            js = self._job_service()
            job = await self._resolve_automation_job(js, item)
            if job is None:
                return
            if job.status == JobStatus.DELEGATED:
                logger.warning(
                    "Outbox: delegated job %s left DELEGATED after %s item=%s error_code=%s",
                    job.job_id, log_label, item.id, error_code,
                )
                return
            await js.mark_failed(
                job, error=error, error_code=error_code, retryable=retryable,
            )
        except Exception as exc:
            logger.error("Outbox job %s reconciliation failed: %s", log_label, exc)

    async def process_item(self, item: OutboxItem) -> bool:
        """Execute one claimed outbox item and reconcile its AutomationJob."""
        from services.publish_orchestration import execute_governed_publish

        async def job_transition(status):
            if not item.automation_job_id:
                return
            try:
                from models.automation_job import JobStatus
                js = self._job_service()
                job = await self._resolve_automation_job(js, item)
                if job is None:
                    return
                if status == JobStatus.PUBLISHING and job.status == JobStatus.DELEGATED:
                    # A delegated slot has no DELEGATED -> PUBLISHING edge and
                    # must stay DELEGATED until a confirmed publish receipt.
                    logger.info(
                        "Outbox: delegated job %s stays DELEGATED while its publish runs item=%s",
                        job.job_id, item.id,
                    )
                    return
                await js.transition(job, status)
            except Exception as exc:
                logger.error("Outbox job transition failed job=%s status=%s: %s", item.automation_job_id, status, exc)

        try:
            from models.automation_job import JobStatus
            await job_transition(JobStatus.PUBLISHING)
            payload = dict(item.payload or {})
            self._validate_director_handoff(item)
            media_url = payload.get("media_url")
            image_bytes = None
            encoded = payload.get("image_bytes_b64")
            if encoded:
                try:
                    image_bytes = base64.b64decode(encoded)
                except Exception as exc:
                    raise RuntimeError(f"Invalid persisted media payload: {exc}")

            result = await execute_governed_publish(
                container=self._container,
                workspace_id=item.workspace_id,
                brand_id=item.brand_id,
                platform=item.platform,
                topic=item.topic or "",
                caption=item.caption or "",
                # "outbox" is the canonical authorized drainer source; the
                # pipeline already treats manual/scheduled/outbox publishes as
                # entry-point-authorized rather than convening governance again.
                source="outbox",
                risk_level=item.risk_level,
                decision_id=item.decision_id,
                idempotency_key=item.idempotency_key,
                scheduled_post_id=(item.payload or {}).get("scheduled_post_id"),
                automation_job_id=item.automation_job_id,
                image_url=media_url,
                image_bytes=image_bytes,
                dry_run=False,
            )

            receipt = self._extract_receipt(result)

            # ── Receipt contract at the outbox boundary ───────────
            # Only a real post ID justifies `published`. Anything that claims
            # success without one is honestly downgraded to `uncertain`.
            if receipt["status"] == "ok" and receipt["platform_post_id"]:
                item.status = "published"
                item.platform_post_id = receipt["platform_post_id"]
                item.published_at = datetime.now(timezone.utc)
                item.last_error = None
                # Persist receipt metadata (page/account/mode) for audit
                item.payload = {
                    **(item.payload or {}),
                    "page_id": receipt.get("page_id"),
                    "account_id": receipt.get("account_id"),
                    "mode": receipt.get("mode"),
                    "receipt": {
                        "post_id": receipt["platform_post_id"],
                        "page_id": receipt.get("page_id"),
                        "account_id": receipt.get("account_id"),
                    },
                }
                if not self._finalize_durable(item, status="published", post_id=item.platform_post_id):
                    item.status = "uncertain"
                    item.last_error = "Durable finalization lost worker lease; reconcile before retry"
                    with self._lock:
                        self._mem[item.id] = item
                    return False
                self._finalize_scheduled_post(item, "published")
                item.locked_until = None
                item.locked_by = None
                self._save(item)
                if item.automation_job_id:
                    await self._reconcile_published_job(item, result)
                return True

            if receipt["status"] == "ok" and not receipt["platform_post_id"]:
                # Fabricated success — downgrade to uncertain explicitly.
                logger.warning(
                    "Outbox: publish reported success without platform_post_id id=%s — "
                    "classifying uncertain",
                    item.id,
                )
                receipt["status"] = "uncertain"
                receipt["reconciliation_required"] = True
                if not receipt.get("error"):
                    receipt["error"] = "Publish reported success without a post ID"

            # ── Non-success: uncertain or failed ─────────────────
            if receipt["status"] == "uncertain" or receipt.get("reconciliation_required"):
                item.status = "uncertain"
                item.last_error = str(receipt.get("error") or "External side effect uncertain")[:500]
                # Preserve receipt metadata even for ambiguous outcomes — the
                # reconciliation worker needs page_id/account_id to look up.
                item.payload = {
                    **(item.payload or {}),
                    "page_id": receipt.get("page_id"),
                    "account_id": receipt.get("account_id"),
                    "mode": receipt.get("mode") or "live",
                }
                if not self._finalize_durable(item, status="uncertain", error=item.last_error):
                    item.status = "uncertain"
                    item.last_error = "Durable uncertain finalization unavailable; reconcile before retry"
                    with self._lock:
                        self._mem[item.id] = item
                    return False
                self._finalize_scheduled_post(item, "uncertain", item.last_error)
                item.locked_until = None
                item.locked_by = None
                self._save(item)
                if item.automation_job_id:
                    await self._reconcile_failed_job(
                        item,
                        error=item.last_error or "publish uncertain",
                        error_code="PUBLISH_UNCERTAIN",
                        retryable=False,
                        log_label="uncertain",
                    )
                return False

            # Explicit failure
            item.status = "failed"
            item.last_error = str(receipt.get("error") or "publish failed")[:500]
            if not self._finalize_durable(item, status=item.status, error=item.last_error):
                item.status = "uncertain"
                item.last_error = "Durable failure finalization unavailable; reconcile before retry"
                with self._lock:
                    self._mem[item.id] = item
                return False
            self._finalize_scheduled_post(item, "failed", item.last_error)
            item.locked_until = None
            item.locked_by = None
            self._save(item)
            if item.automation_job_id:
                await self._reconcile_failed_job(
                    item,
                    error=item.last_error or "publish failed",
                    error_code="PUBLISH_FAILED",
                    retryable=item.status != "dead",
                    log_label="failure",
                )
            return False

        except Exception as exc:
            # A timeout/transport exception is inherently ambiguous for an
            # external publish. Quarantine until an operator/provider lookup
            # establishes whether the side effect occurred.
            item.status = "uncertain"
            item.last_error = str(exc)[:500]
            if not self._finalize_durable(item, status=item.status, error=item.last_error):
                item.status = "uncertain"
                item.last_error = "Durable exception finalization unavailable; reconcile before retry"
                with self._lock:
                    self._mem[item.id] = item
            else:
                self._finalize_scheduled_post(item, "uncertain", item.last_error)
                item.locked_until = None
                item.locked_by = None
                self._save(item)
            logger.warning("Outbox process failed id=%s err=%s", item.id, exc)
            return False

    async def drain_once(self, limit: int = 10) -> Dict[str, int]:
        batch = self.claim_batch(limit=limit)
        ok = fail = 0
        for item in batch:
            if await self.process_item(item):
                ok += 1
            else:
                fail += 1
        return {"claimed": len(batch), "published": ok, "failed": fail}

    def _signal_drainer(self) -> None:
        """Wake a sleeping drainer. Safe to call from any thread.

        Enqueue and save both run on whatever thread the caller uses (including
        a worker thread), so the wake is scheduled onto the drainer's loop
        rather than touching the event from outside it.
        """
        event = self._wake_event
        loop = self._drainer_loop
        if event is None or loop is None:
            return
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:
            # The loop has already closed; no drainer is waiting on it.
            return

    async def _wait_for_work_or_timeout(self, delay: float) -> bool:
        """Sleep up to ``delay``; return True when an enqueue/save woke us."""
        event = self._wake_event
        if event is None:
            await asyncio.sleep(delay)
            return False
        try:
            await asyncio.wait_for(event.wait(), timeout=delay)
            return True
        except asyncio.TimeoutError:
            return False

    @staticmethod
    def _next_drain_delay(current: float, minimum: float, maximum: float) -> float:
        return min(maximum, max(minimum, current * 2.0))

    def _jittered_drain_delay(self, delay: float) -> float:
        spread = self._drain_jitter_ratio
        return delay * random.uniform(1.0 - spread, 1.0 + spread)

    async def start_drainer(
        self, interval_seconds: float = IDLE_DRAIN_MIN_SECONDS,
    ) -> None:
        if self._running:
            return
        self._running = True
        idle_min = max(0.1, float(interval_seconds))
        idle_max = max(idle_min, float(self.IDLE_DRAIN_MAX_SECONDS))
        self._wake_event = asyncio.Event()
        try:
            self._drainer_loop = asyncio.get_running_loop()
        except RuntimeError:  # pragma: no cover - start_drainer is awaited in a loop
            self._drainer_loop = None

        async def loop():
            idle_delay = idle_min
            error_delay = idle_min
            while self._running:
                # Clear before claiming so a wake that arrives while this
                # iteration is working is still honoured by the next wait.
                self._wake_event.clear()
                try:
                    stats = await self.drain_once()
                    error_delay = idle_min
                    if stats["claimed"]:
                        logger.info("Outbox drain: %s", stats)
                        idle_delay = idle_min
                        continue
                    delay = self._jittered_drain_delay(idle_delay)
                    idle_delay = self._next_drain_delay(idle_delay, idle_min, idle_max)
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    logger.debug("Outbox drain soft: %s", exc)
                    delay = self._jittered_drain_delay(error_delay)
                    error_delay = self._next_drain_delay(error_delay, idle_min, idle_max)
                    idle_delay = idle_min
                await self._wait_for_work_or_timeout(delay)

        self._drainer_task = asyncio.create_task(loop(), name="publish-outbox-drainer")
        logger.info("Publish outbox drainer started")

    async def stop_drainer(self) -> None:
        self._running = False
        # A sleeping drainer must observe the stop flag now, not after its
        # idle delay elapses.
        self._signal_drainer()
        if self._drainer_task:
            self._drainer_task.cancel()
            try:
                await self._drainer_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
            self._drainer_task = None
        self._wake_event = None
        self._drainer_loop = None


publish_outbox = PublishOutbox()


def enqueue(**kwargs):
    """Canonical module-level enqueue API used by the action pipeline."""
    return publish_outbox.enqueue(**kwargs)


_outbox_singleton = None

def get_publish_outbox():
    global _outbox_singleton
    if _outbox_singleton is None:
        _outbox_singleton = PublishOutbox()
    return _outbox_singleton
