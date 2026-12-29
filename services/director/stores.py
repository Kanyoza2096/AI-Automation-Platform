"""
KANYOZA DIRECTOR — Storage Layer
=================================

Two store implementations behind a common shape:

  AsyncSupabaseStore — durable, PostgreSQL-backed. Used in production.
  InMemoryStore      — bounded, process-local. Used in dev / tests / when
                       no Supabase client is available.

Both expose the same method surface so the Director can swap them
transparently. The AsyncSupabaseStore wraps every query in a retry loop
with a circuit breaker; transport failures trigger a pooled client
re-acquisition so a dead HTTP connection does not poison subsequent calls.

Dependency order: utils → models → stores. This module must not import
from core or api.

v5.4 CHANGES:
  - _refresh_client() no longer calls create_fresh_service_client().
    That factory built a brand-new Supabase client on every transport
    failure, and on supabase-py <2.6 the construction went through the
    ClientOptions(httpx_client=...) fallback path mid-flight — producing
    a GOAWAY cascade every 30 minutes and failing every
    director_observations insert (bug report 2026-10-26, Director
    refresh loop). The new path re-acquires the process-wide singleton
    via get_service_client_from_settings(), which was built at boot with
    an HTTP/1.1 pooled transport. No new httpx.Client is constructed,
    no ClientOptions re-parse, no fresh-pool exhaustion mid-flight.

v5.3 CHANGES:
  - Both stores gain list_learnings_since(since, limit). Used by
    Director._replay_learning_history at startup to reconstruct
    LearningLoop state from the durable log.
  - save_learning now accepts the full LearningSignal dict shape
    (capability, sector, outcome, duration_ms, error_type, context,
    timestamp). The context field carries target and error_class
    — no schema change needed; the payload is JSON.
  - InMemoryStore.list_learnings_since filters by timestamp when present.

No behavior change until the Director is updated to call the new method.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import hashlib
import time
from collections import deque
from dataclasses import asdict
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from .utils import safe, iso, iso_now
from .models import (
    AsyncCircuitBreaker,
    Decision,
    Observation,
    SupabaseErrorClassifier,
    Status,
    Task,
)

log = logging.getLogger("kanyoza.director")


def _cognition_scope_fields(payload: dict):
    """Normalize cognition ownership without guessing tenant identity.

    Platform, workspace and legacy-unclassified are mutually exclusive.
    A workspace requires a concrete ID; reserved platform sentinels are not
    workspace IDs. Ambiguous legacy payloads remain unclassified.
    """
    if not isinstance(payload, dict):
        return None
    raw_scope = str(payload.get("scope_type") or "").strip().lower()
    workspace_id = str(payload.get("workspace_id") or "").strip() or None
    if workspace_id and workspace_id.lower() in {"platform", "unbound", "legacy_unclassified"}:
        return None

    if not raw_scope and not workspace_id:
        candidates = payload.get("candidates")
        task_candidates = [
            item for item in (candidates if isinstance(candidates, list) else [])
            if isinstance(item, dict) and item.get("kind") == "task"
        ]
        if task_candidates:
            inferred = set()
            for item in task_candidates:
                candidate_scope = str(item.get("scope_type") or "").strip().lower()
                candidate_workspace = str(item.get("workspace_id") or "").strip() or None
                if candidate_workspace:
                    if candidate_workspace.lower() in {"platform", "unbound", "legacy_unclassified"}:
                        return None
                    if candidate_scope not in {"", "workspace"}:
                        return None
                    inferred.add(("workspace", candidate_workspace))
                elif candidate_scope in {"platform", "legacy_unclassified"}:
                    inferred.add((candidate_scope, None))
                else:
                    inferred.add(("legacy_unclassified", None))
            if len(inferred) == 1:
                raw_scope, workspace_id = next(iter(inferred))
            else:
                raw_scope = "legacy_unclassified"

    if workspace_id:
        if raw_scope not in {"", "workspace"}:
            return None
        return "workspace", workspace_id
    scope_type = raw_scope or "legacy_unclassified"
    if scope_type not in {"platform", "legacy_unclassified"}:
        return None
    return scope_type, None


# ═══════════════════════════════════════════════════════════════════════════
# ASYNC SUPABASE STORE
# ═══════════════════════════════════════════════════════════════════════════

class AsyncSupabaseStore:
    """PostgreSQL-backed store via Supabase (async)."""

    durable = True

    # Retained history is a cap, not a per-write invariant. Pruning on every
    # observation write turned one hot table into an excess-row SELECT plus a
    # DELETE per write; the destination project answered those with statement
    # timeouts (GET /director_observations?...&offset=500&limit=1000 -> 500).
    PRUNE_MIN_INTERVAL_SECONDS = 60.0
    PRUNE_THROTTLE_MAX_SCOPES = 512

    def __init__(
        self,
        supabase_client,
        *,
        prune_min_interval_seconds: Optional[float] = None,
        monotonic_clock: Optional[Callable[[], float]] = None,
    ):
        self.supabase = supabase_client
        self._client_factory: Optional[Callable[[], Any]] = None
        self._refresh_lock = asyncio.Lock()
        try:
            from services.supabase import get_service_client_from_settings
            self._client_factory = get_service_client_from_settings
        except Exception as exc:
            log.warning(
                "Director DB: pooled Supabase client factory unavailable: %s",
                str(exc)[:200],
            )
        self.circuit_breaker = AsyncCircuitBreaker(name="supabase_store")
        self.last_error: Optional[Exception] = None
        # Per-process retention throttle, keyed per table + ownership scope so
        # one workspace can never suppress another workspace's retention.
        interval = (
            self.PRUNE_MIN_INTERVAL_SECONDS
            if prune_min_interval_seconds is None
            else prune_min_interval_seconds
        )
        self._prune_min_interval_seconds = max(0.0, float(interval))
        self._monotonic: Callable[[], float] = monotonic_clock or time.monotonic
        self._prune_last_success: Dict[Tuple[str, str, str, str], float] = {}
        self._prune_inflight: set[Tuple[str, str, str, str]] = set()

    @staticmethod
    def _is_transport_failure(exc: Exception) -> bool:
        """Identify failures where reusing the HTTP transport is unsafe."""
        names = {
            "ConnectError", "ConnectTimeout", "ReadError", "ReadTimeout",
            "WriteError", "WriteTimeout", "PoolTimeout", "RemoteProtocolError",
            "LocalProtocolError", "NetworkError", "ConnectionError",
            "BrokenPipeError", "ConnectionResetError", "ConnectionAbortedError",
        }
        if exc.__class__.__name__ in names:
            return True
        text = str(exc).lower()
        return any(token in text for token in (
            "broken pipe", "connectionterminated", "connection terminated",
            "remoteprotocolerror", "connection reset", "connection aborted",
            "connection refused", "connection pool", "transport",
        ))

    async def _refresh_client(self) -> bool:
        """Re-acquire the pooled Supabase client after a transport failure.

        The client is a process-wide singleton built at boot with an
        HTTP/1.1 pooled transport. Calling the factory returns the same
        instance — no new httpx.Client is constructed, no ClientOptions
        re-parse, no fresh-pool exhaustion mid-flight. If the singleton
        itself is broken (None), this is a no-op and the retry loop
        degrades to the circuit breaker.

        History: this method previously called
        create_fresh_service_client(), which built a brand-new client on
        every transport failure. That path hit the supabase-py <2.6
        ClientOptions fallback mid-flight and produced a GOAWAY cascade
        every 30 minutes (bug report 2026-10-26, Director refresh loop).
        """
        if not self._client_factory:
            return False
        async with self._refresh_lock:
            try:
                client = await asyncio.to_thread(self._client_factory)
                if client is not None:
                    self.supabase = client
                    log.info(
                        "Director DB: re-acquired pooled Supabase client "
                        "after transport failure"
                    )
                    return True
            except Exception as exc:
                log.warning(
                    "Director DB: Supabase client re-acquisition failed: %s",
                    str(exc)[:200],
                )
        return False

    async def _execute_with_retry(
        self,
        operation_name: str,
        fn: Callable,
        max_retries: int = 2,
    ) -> Optional[Any]:
        self.last_error = None
        if self.circuit_breaker.is_open:
            return None

        last_error = None
        for attempt in range(max_retries + 1):
            try:
                current_fn = fn
                loop = asyncio.get_running_loop()
                result = await loop.run_in_executor(None, current_fn)
                await self.circuit_breaker._record_success()
                self.last_error = None
                return result
            except Exception as exc:
                last_error = exc
                self.last_error = exc
                status = SupabaseErrorClassifier._extract_status(exc)

                if SupabaseErrorClassifier.is_permanent(exc):
                    await self.circuit_breaker._record_failure()
                    log.error(
                        "Director DB: '%s' FAILED (HTTP %s, permanent): %s",
                        operation_name, status, SupabaseErrorClassifier.describe(exc),
                    )
                    return None

                if attempt >= max_retries:
                    await self.circuit_breaker._record_failure()
                    log.error(
                        "Director DB: '%s' FAILED after %d retries (HTTP %s): %s",
                        operation_name, max_retries, status,
                        SupabaseErrorClassifier.describe(exc),
                    )
                    return None

                if self._is_transport_failure(exc):
                    await self._refresh_client()

                delay = min(1.0 * (2 ** attempt), 10.0)
                delay *= random.uniform(0.75, 1.25)
                log.warning(
                    "Director DB: '%s' attempt %d/%d failed (%s). Retrying in %.1fs...",
                    operation_name, attempt + 1, max_retries,
                    "transport" if self._is_transport_failure(exc) else "retryable",
                    delay,
                )
                await asyncio.sleep(delay)
        return None

    @staticmethod
    def _admission_rpc_data(response, operation: str):
        if response is None or not hasattr(response, "data"):
            raise RuntimeError("admission_persistence_unavailable:" + operation)
        payload = response.data
        if isinstance(payload, list) and len(payload) == 1 and isinstance(payload[0], dict):
            payload = payload[0]
        return payload

    async def save_director_admission_approval(self, record: dict) -> dict:
        """Persist an approval and its grant audit row in one database transaction."""
        response = await self._execute_with_retry(
            "grant Director admission approval",
            lambda: self.supabase.rpc("grant_director_admission_approval", {
                "p_approval_id": record["approval_id"],
                "p_scope": record["scope"],
                "p_workspace_id": record["workspace_id"],
                "p_subject_id": record["subject_id"],
                "p_requested_by": record["requested_by"],
                "p_approved_by": record["approved_by"],
                "p_reason": record["reason"],
                "p_issued_at": record["issued_at"],
                "p_expires_at": record["expires_at"],
            }).execute(),
        )
        payload = self._admission_rpc_data(response, "grant")
        if not isinstance(payload, dict):
            raise RuntimeError("admission_persistence_uncertain:grant")
        return dict(payload)

    async def revoke_director_admission_approval(
        self, *, approval_id: str, workspace_id: str, revoked_by: str, reason: str,
    ) -> Optional[dict]:
        """Revoke one approval and append its audit event atomically."""
        response = await self._execute_with_retry(
            "revoke Director admission approval",
            lambda: self.supabase.rpc("revoke_director_admission_approval", {
                "p_approval_id": approval_id,
                "p_workspace_id": workspace_id,
                "p_revoked_by": revoked_by,
                "p_reason": reason,
            }).execute(),
        )
        payload = self._admission_rpc_data(response, "revoke")
        return dict(payload) if isinstance(payload, dict) else None

    async def revoke_director_admission_subject(
        self, *, scope: str, subject_id: str, revoked_by: str, reason: str,
        workspace_id: Optional[str] = None,
    ) -> list[dict]:
        """Invalidate subject approvals and audit all revocations atomically."""
        response = await self._execute_with_retry(
            "revoke Director admission approvals for subject",
            lambda: self.supabase.rpc("revoke_director_admission_subject", {
                "p_scope": scope,
                "p_workspace_id": workspace_id,
                "p_subject_id": subject_id,
                "p_revoked_by": revoked_by,
                "p_reason": reason,
            }).execute(),
        )
        payload = self._admission_rpc_data(response, "revoke_subject")
        if not isinstance(payload, list):
            raise RuntimeError("admission_persistence_uncertain:revoke_subject")
        return [dict(row) for row in payload if isinstance(row, dict)]

    async def check_director_admission_approval(
        self, *, scope: str, workspace_id: str, subject_id: str,
    ) -> dict:
        """Check durable approval state and record the decision atomically."""
        response = await self._execute_with_retry(
            "check Director admission approval",
            lambda: self.supabase.rpc("check_director_admission_approval", {
                "p_scope": scope,
                "p_workspace_id": workspace_id,
                "p_subject_id": subject_id,
            }).execute(),
        )
        payload = self._admission_rpc_data(response, "check")
        if not isinstance(payload, dict):
            raise RuntimeError("admission_persistence_uncertain:check")
        return dict(payload)

    async def get_director_admission_approval(
        self, *, approval_id: str, workspace_id: str,
    ) -> Optional[dict]:
        response = await self._execute_with_retry(
            "get scoped Director admission approval",
            lambda: self.supabase.table("director_admission_approvals")
            .select("*").eq("approval_id", approval_id)
            .eq("workspace_id", workspace_id).limit(1).execute(),
        )
        if response is None:
            raise RuntimeError("admission_persistence_unavailable:get")
        return dict(response.data[0]) if response.data else None

    async def list_director_admission_approvals(
        self, *, workspace_id: str,
    ) -> list[dict]:
        response = await self._execute_with_retry(
            "list active Director admission approvals",
            lambda: self.supabase.table("director_admission_approvals")
            .select("*").eq("workspace_id", workspace_id)
            .is_("revoked_at", "null").gt("expires_at", iso_now())
            .order("expires_at", desc=True).limit(2000).execute(),
        )
        if response is None:
            raise RuntimeError("admission_persistence_unavailable:list")
        return [dict(row) for row in (response.data or []) if isinstance(row, dict)]

    async def list_director_admission_audit(
        self, *, workspace_id: str,
    ) -> list[dict]:
        response = await self._execute_with_retry(
            "list workspace Director admission audit",
            lambda: self.supabase.table("director_admission_audit")
            .select("payload").eq("workspace_id", workspace_id)
            .order("id", desc=False).limit(2000).execute(),
        )
        if response is None:
            raise RuntimeError("admission_persistence_unavailable:audit")
        return [
            dict(row["payload"])
            for row in (response.data or [])
            if isinstance(row, dict) and isinstance(row.get("payload"), dict)
        ]

    async def add_task_dependency_atomic(
        self,
        *,
        task_id: str,
        dependency_id: str,
        scope_type: str,
        workspace_id: Optional[str],
        new_mission_id: str,
    ) -> dict:
        """Atomically add a same-scope edge and resolve shared mission identity."""
        if scope_type not in {"workspace", "platform"}:
            raise ValueError("task_dependency_scope_invalid")
        if scope_type == "workspace" and not (workspace_id and workspace_id.strip()):
            raise ValueError("task_dependency_workspace_required")
        if scope_type == "platform" and workspace_id is not None:
            raise ValueError("task_dependency_platform_workspace_must_be_null")
        params = {
            "p_task_id": str(task_id),
            "p_dependency_id": str(dependency_id),
            "p_scope_type": scope_type,
            "p_workspace_id": workspace_id,
            "p_new_mission_id": str(new_mission_id),
        }
        response = await self._execute_with_retry(
            "atomically add Director task dependency",
            lambda: self.supabase.rpc("add_director_task_dependency_atomic", params).execute(),
        )
        if response is None or not hasattr(response, "data"):
            raise RuntimeError("task_dependency_persistence_uncertain")
        payload = response.data
        if isinstance(payload, list) and payload:
            payload = payload[0]
        if not isinstance(payload, dict):
            raise RuntimeError("task_dependency_persistence_uncertain")
        if not isinstance(payload.get("task"), dict) or not isinstance(payload.get("dependency"), dict):
            raise RuntimeError("task_dependency_persistence_uncertain")
        return payload

    async def save_task(self, task: Task) -> bool:
        """Persist a task and report whether the write was acknowledged."""
        workspace_id = str(task.workspace_id).strip() if task.workspace_id else None
        scope_type = "workspace" if workspace_id else task.scope_type
        if scope_type not in {"platform", "workspace", "legacy_unclassified"}:
            log.error("Director DB: refusing task with invalid ownership scope")
            return False
        if scope_type == "workspace" and not workspace_id:
            log.error("Director DB: refusing workspace task without workspace_id")
            return False
        if scope_type != "workspace" and workspace_id:
            log.error("Director DB: refusing non-workspace task with workspace_id")
            return False
        result = await self._execute_with_retry(
            "insert into director_tasks",
            lambda: self.supabase.table("director_tasks").upsert({
                "id": task.id,
                "workspace_id": workspace_id,
                "scope_type": scope_type,
                "payload": safe(asdict(task)),
                "created_at": iso(task.created_at),
                "status": task.status.value,
            }).execute(),
        )
        return result is not None

    async def stage_mission_admission(
        self, *, workspace_id: str, idempotency_key: str, plan_id: str,
        mission_id: str, request_fingerprint: str, tasks: list[dict],
    ) -> Optional[dict]:
        """Atomically persist a staged mission and its idempotency receipt."""
        result = await self._execute_with_retry(
            "stage Director mission admission",
            lambda: self.supabase.rpc("stage_director_mission", {
                "p_workspace_id": workspace_id,
                "p_idempotency_key": idempotency_key,
                "p_plan_id": plan_id,
                "p_mission_id": mission_id,
                "p_request_fingerprint": request_fingerprint,
                "p_tasks": tasks,
            }).execute(),
        )
        if result is None:
            return None
        payload = result.data
        if isinstance(payload, list) and payload:
            payload = payload[0]
        return payload if isinstance(payload, dict) else None

    async def brand_belongs_to_workspace(self, brand_id: str, workspace_id: str) -> bool:
        """Confirm a brand target is owned by the requesting workspace."""
        result = await self._execute_with_retry(
            "verify Director mission brand ownership",
            lambda: self.supabase.table("brands")
            .select("id").eq("id", brand_id)
            .eq("workspace_id", workspace_id).limit(1).execute(),
        )
        return bool(result and result.data)

    async def get_task(self, task_id: str) -> Optional[dict]:
        result = await self._execute_with_retry(
            "get from director_tasks",
            lambda: self.supabase.table("director_tasks")
            .select("*").eq("id", task_id).limit(1).execute(),
        )
        return dict(result.data[0]) if result and result.data else None

    async def get_workspace_task(self, *, task_id: str, workspace_id: str) -> Optional[dict]:
        """Fetch one canonical task using database-enforced workspace ownership."""
        scoped_workspace_id = str(workspace_id or "").strip()
        scoped_task_id = str(task_id or "").strip()
        if not scoped_workspace_id or not scoped_task_id:
            raise ValueError("task_id and workspace_id are required")
        result = await self._execute_with_retry(
            "get canonical Director workspace task",
            lambda: self.supabase.table("director_tasks").select("*")
            .eq("id", scoped_task_id)
            .eq("scope_type", "workspace")
            .eq("workspace_id", scoped_workspace_id)
            .limit(1).execute(),
        )
        if result is None:
            raise RuntimeError("workspace_task_read_unavailable")
        return dict(result.data[0]) if result.data else None

    async def list_tasks(
        self, limit: int = 200, *, workspace_id: Optional[str] = None,
        scope_type: str = "platform",
    ) -> List[dict]:
        """List one ownership scope only; never mix tenant and platform tasks."""
        if scope_type not in {"platform", "workspace", "legacy_unclassified"}:
            raise ValueError("invalid Director task scope")
        if scope_type == "workspace" and not (workspace_id and workspace_id.strip()):
            raise ValueError("workspace_id is required for workspace task reads")
        query = self.supabase.table("director_tasks").select("*")
        query = query.eq("scope_type", scope_type)
        if scope_type == "workspace":
            query = query.eq("workspace_id", workspace_id.strip())
        elif workspace_id is not None:
            raise ValueError("workspace_id cannot be combined with a non-workspace scope")
        result = await self._execute_with_retry(
            "list Director tasks by ownership scope",
            lambda: query.order("created_at", desc=True).limit(limit).execute(),
        )
        return [dict(row) for row in (result.data or [])] if result else []

    async def list_workspace_tasks(self, *, workspace_id: str, limit: int = 2000) -> List[dict]:
        """Read canonical task rows for one workspace only.

        This is a request-scoped read used to project persisted mission state
        after a process restart. It never widens to other tenants and never
        mutates the Director's in-memory scheduling map.
        """
        if not (workspace_id and str(workspace_id).strip()):
            raise ValueError("workspace_id is required for workspace task reads")
        # Fetch one extra row so the graph projection can state explicitly
        # when its bounded result is incomplete.
        bounded_limit = max(1, min(int(limit), 2001))
        page_size = min(500, bounded_limit)
        scoped_workspace_id = str(workspace_id).strip()
        rows: List[dict] = []
        cursor_created_at: Optional[str] = None
        cursor_id: Optional[str] = None

        # Keyset pagination plus a unique secondary order avoids unstable
        # offset pages when multiple tasks share the same created_at value.
        while len(rows) < bounded_limit:
            requested = min(page_size, bounded_limit - len(rows))
            query = (
                self.supabase.table("director_tasks").select("*")
                .eq("scope_type", "workspace")
                .eq("workspace_id", scoped_workspace_id)
                .order("created_at", desc=True)
                .order("id", desc=True)
                .limit(requested)
            )
            if cursor_created_at is not None and cursor_id is not None:
                query = query.or_(
                    "created_at.lt.{created},and(created_at.eq.{created},id.lt.{task_id})".format(
                        created=cursor_created_at,
                        task_id=cursor_id,
                    )
                )
            result = await self._execute_with_retry(
                "list canonical Director workspace tasks",
                lambda query=query: query.execute(),
            )
            if result is None:
                raise RuntimeError("workspace_task_read_unavailable")

            page = [dict(row) for row in (result.data or [])]
            rows.extend(page)
            if len(page) < requested or not page:
                break

            last = page[-1]
            last_created_at = last.get("created_at")
            last_id = last.get("id")
            if not last_created_at or not last_id:
                raise RuntimeError("workspace_task_pagination_cursor_unavailable")
            cursor_created_at = str(last_created_at)
            cursor_id = str(last_id)

        return rows

    async def list_approved_workspace_tasks(self, limit: int = 5000) -> List[dict]:
        """Internal recovery scan; never exposed to workspace-facing API callers."""
        bounded_limit = max(1, min(int(limit), 5000))
        page_size = min(1000, bounded_limit)
        rows: List[dict] = []
        for offset in range(0, bounded_limit, page_size):
            result = await self._execute_with_retry(
                "list approved workspace tasks for Director journal reconciliation",
                lambda offset=offset: self.supabase.table("director_tasks").select("*")
                .eq("scope_type", "workspace")
                .eq("status", Status.APPROVED.value)
                .order("created_at", desc=True)
                .range(offset, offset + page_size - 1)
                .execute(),
            )
            if result is None:
                raise RuntimeError("approved_workspace_task_recovery_scan_unavailable")
            page = [dict(row) for row in (result.data or [])]
            rows.extend(page)
            if len(page) < page_size:
                break
        return rows

    MAX_PERSISTED_OBSERVATIONS = 500
    MAX_PERSISTED_DECISIONS = 250
    MAX_PERSISTED_LEARNINGS = 500
    MAX_PERSISTED_DECISION_TRACES = 200
    MAX_PERSISTED_MEMORY_RECORDS = 2000

    @staticmethod
    def _prune_scope_key(
        table_name: str, scope_type: Optional[str], workspace_id: Optional[str],
        workspace_id_is_null: bool,
    ) -> Tuple[str, str, str, str]:
        """Identity of one retention scope: table + owner.

        A null-workspace scope and an unscoped one are kept apart from each
        other and from real workspace ids, so pruning one can never be credited
        to another.
        """
        if workspace_id is not None:
            owner = ("workspace", str(workspace_id))
        elif workspace_id_is_null:
            owner = ("null", "")
        else:
            owner = ("any", "")
        return (str(table_name), str(scope_type or ""), owner[0], owner[1])

    def _prune_due(self, key: Tuple[str, str, str, str]) -> bool:
        interval = self._prune_min_interval_seconds
        if interval <= 0:
            return True
        last_success = self._prune_last_success.get(key)
        return last_success is None or (self._monotonic() - last_success) >= interval

    def _remember_prune_success(self, key: Tuple[str, str, str, str]) -> None:
        now = self._monotonic()
        self._prune_last_success[key] = now
        if len(self._prune_last_success) > self.PRUNE_THROTTLE_MAX_SCOPES:
            interval = self._prune_min_interval_seconds
            for stale_key, stamp in list(self._prune_last_success.items()):
                if (now - stamp) >= interval:
                    self._prune_last_success.pop(stale_key, None)

    async def _prune_recent_records(
        self, table_name: str, max_rows: int, *,
        scope_type: Optional[str] = None, workspace_id: Optional[str] = None,
        workspace_id_is_null: bool = False,
    ) -> bool:
        """Retain bounded history without pruning another workspace's observations.

        Throttled per table + ownership scope: a scope prunes at most once per
        ``PRUNE_MIN_INTERVAL_SECONDS``. The throttle stamp is only recorded
        after the whole attempt succeeded, so a database error leaves the scope
        immediately retryable. Returns True when a prune attempt succeeded.
        """
        key = self._prune_scope_key(table_name, scope_type, workspace_id, workspace_id_is_null)
        if not self._prune_due(key):
            return False
        # Two concurrent writes in one scope must not both issue the query.
        if key in self._prune_inflight:
            return False
        self._prune_inflight.add(key)
        try:
            def excess_query():
                query = self.supabase.table(table_name).select("id")
                if scope_type is not None:
                    query = query.eq("scope_type", scope_type)
                if workspace_id is not None:
                    query = query.eq("workspace_id", workspace_id)
                elif workspace_id_is_null:
                    query = query.is_("workspace_id", "null")
                return query.order("timestamp", desc=True).range(max_rows, max_rows + 999).execute()

            rows = await self._execute_with_retry(
                f"select excess rows from {table_name}",
                excess_query,
            )
            if rows is None:
                log.debug(
                    "Director DB: retention read unavailable for %s (%s); will retry",
                    table_name, key[2],
                )
                return False
            excess_ids = [row.get("id") for row in (rows.data or []) if row.get("id")]
            if excess_ids:
                deleted = await self._execute_with_retry(
                    f"prune excess rows from {table_name}",
                    lambda: self.supabase.table(table_name).delete().in_("id", excess_ids).execute(),
                )
                if deleted is None:
                    log.debug(
                        "Director DB: retention delete unavailable for %s (%s); will retry",
                        table_name, key[2],
                    )
                    return False
            self._remember_prune_success(key)
            return True
        finally:
            self._prune_inflight.discard(key)

    async def save_decision(self, decision: Decision) -> None:
        payload = safe(asdict(decision))
        record_scope = str(payload.get("record_scope") or "legacy_unclassified")
        workspace_id = str(payload.get("workspace_id") or "").strip() or None
        if record_scope not in {"platform", "workspace", "legacy_unclassified"}:
            raise ValueError("invalid Director decision scope")
        if (record_scope == "workspace") != bool(workspace_id):
            raise ValueError("Director decision workspace ownership is inconsistent")
        payload["record_scope"] = record_scope
        payload["workspace_id"] = workspace_id
        result = await self._execute_with_retry(
            "insert into director_decisions",
            lambda: self.supabase.table("director_decisions").upsert({
                "id": decision.id,
                "workspace_id": workspace_id,
                "payload": payload,
                "timestamp": iso(decision.timestamp),
            }).execute(),
        )
        if result is not None:
            await self._prune_recent_records(
                "director_decisions", self.MAX_PERSISTED_DECISIONS,
                workspace_id=workspace_id,
                workspace_id_is_null=workspace_id is None,
            )

    async def list_decisions(
        self, limit: int = 100, *, scope_type: str = "platform",
        workspace_id: Optional[str] = None,
    ) -> List[dict]:
        if scope_type not in {"platform", "workspace", "legacy_unclassified"}:
            raise ValueError("invalid Director decision scope")
        if scope_type == "workspace" and not (workspace_id and workspace_id.strip()):
            raise ValueError("workspace_id is required for workspace decision reads")
        query = self.supabase.table("director_decisions").select("*")
        if scope_type == "workspace":
            query = query.eq("workspace_id", workspace_id.strip())
        else:
            query = query.is_("workspace_id", "null")
        result = await self._execute_with_retry(
            "list from director_decisions",
            lambda: query.order("timestamp", desc=True).limit(max(limit, 2000)).execute(),
        )
        rows = [dict(row) for row in (result.data or [])] if result else []
        filtered = []
        for row in rows:
            payload = row.get("payload")
            raw = payload if isinstance(payload, dict) else {}
            row_scope = str(raw.get("record_scope") or "legacy_unclassified")
            row_workspace = str(row.get("workspace_id") or raw.get("workspace_id") or "").strip() or None
            if row_scope != scope_type:
                continue
            if scope_type == "workspace" and row_workspace != workspace_id.strip():
                continue
            if scope_type != "workspace" and row_workspace is not None:
                continue
            filtered.append(row)
        return filtered[-limit:]

    async def save_decision_trace(self, trace: dict) -> bool:
        if not isinstance(trace, dict) or not trace.get("trace_id"):
            return False
        scope = _cognition_scope_fields(trace)
        if scope is None:
            log.error("Director DB: refusing decision trace with inconsistent ownership scope")
            return False
        scope_type, workspace_id = scope
        payload = safe(trace)
        payload["scope_type"] = scope_type
        payload["workspace_id"] = workspace_id
        result = await self._execute_with_retry(
            "upsert director_decision_traces",
            lambda: self.supabase.table("director_decision_traces").upsert({
                "id": trace["trace_id"],
                "cycle_id": str(trace.get("cycle_id") or ""),
                "scope_type": scope_type,
                "workspace_id": workspace_id,
                "payload": payload,
                "timestamp": trace.get("created_at") or iso_now(),
            }).execute(),
        )
        if result is None:
            return False
        await self._prune_recent_records(
            "director_decision_traces", self.MAX_PERSISTED_DECISION_TRACES,
            scope_type=scope_type, workspace_id=workspace_id,
        )
        return True

    async def list_decision_traces(
        self, limit: int = 200, *, scope_type: str = "platform",
        workspace_id: Optional[str] = None,
    ) -> List[dict]:
        if scope_type not in {"platform", "workspace", "legacy_unclassified"}:
            raise ValueError("invalid Director trace scope")
        if scope_type == "workspace" and not (workspace_id and workspace_id.strip()):
            raise ValueError("workspace_id is required for workspace trace reads")
        query = self.supabase.table("director_decision_traces").select("*").eq(
            "scope_type", scope_type,
        )
        if scope_type == "workspace":
            query = query.eq("workspace_id", workspace_id.strip())
        result = await self._execute_with_retry(
            "list from director_decision_traces",
            lambda: query.order("timestamp", desc=True).limit(limit).execute(),
        )
        rows = [dict(row) for row in (result.data or [])] if result else []
        for row in rows:
            payload = row.get("payload")
            if isinstance(payload, dict):
                payload = dict(payload)
                payload["scope_type"] = row.get("scope_type") or "legacy_unclassified"
                payload["workspace_id"] = row.get("workspace_id")
                row["payload"] = payload
        return rows

    async def save_runtime_state(
        self, key: str, value: dict, *, updated_by: str = "",
    ) -> bool:
        state_key = str(key or "").strip()
        if not state_key or not isinstance(value, dict):
            return False
        result = await self._execute_with_retry(
            "upsert director_runtime_state",
            lambda: self.supabase.table("director_runtime_state").upsert({
                "key": state_key,
                "value": safe(value),
                "updated_by": str(updated_by or "")[:200],
                "updated_at": iso_now(),
            }).execute(),
        )
        return result is not None

    async def get_runtime_state(self, key: str) -> Optional[dict]:
        state_key = str(key or "").strip()
        if not state_key:
            return None
        result = await self._execute_with_retry(
            "get director_runtime_state",
            lambda: self.supabase.table("director_runtime_state")
            .select("value, updated_by").eq("key", state_key).limit(1).execute(),
        )
        if not result or not result.data:
            return None
        row = result.data[0]
        value = row.get("value")
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except Exception:
                return None
        if not isinstance(value, dict):
            return None
        out = dict(value)
        if row.get("updated_by") and "updated_by" not in out:
            out["updated_by"] = row.get("updated_by")
        return out

    async def save_memory_record(self, record: dict) -> bool:
        if not isinstance(record, dict) or not record.get("record_id"):
            return False
        scope = _cognition_scope_fields(record)
        if scope is None:
            log.error("Director DB: refusing memory record with inconsistent ownership scope")
            return False
        scope_type, workspace_id = scope
        payload = safe(record)
        payload["scope_type"] = scope_type
        payload["workspace_id"] = workspace_id
        result = await self._execute_with_retry(
            "upsert director_decision_memory",
            lambda: self.supabase.table("director_decision_memory").upsert({
                "id": record["record_id"],
                "task_id": str(record.get("task_id") or ""),
                "capability": str(record.get("capability") or ""),
                "sector": str(record.get("sector") or ""),
                "scope_type": scope_type,
                "workspace_id": workspace_id,
                "payload": payload,
                "timestamp": record.get("timestamp") or iso_now(),
            }).execute(),
        )
        if result is None:
            return False
        await self._prune_recent_records(
            "director_decision_memory", self.MAX_PERSISTED_MEMORY_RECORDS,
            scope_type=scope_type, workspace_id=workspace_id,
        )
        return True

    async def list_memory_records(
        self, limit: int = 2000, *, scope_type: str = "platform",
        workspace_id: Optional[str] = None,
    ) -> List[dict]:
        if scope_type not in {"platform", "workspace", "legacy_unclassified"}:
            raise ValueError("invalid Director memory scope")
        if scope_type == "workspace" and not (workspace_id and workspace_id.strip()):
            raise ValueError("workspace_id is required for workspace memory reads")
        query = self.supabase.table("director_decision_memory").select("*").eq(
            "scope_type", scope_type,
        )
        if scope_type == "workspace":
            query = query.eq("workspace_id", workspace_id.strip())
        result = await self._execute_with_retry(
            "list from director_decision_memory",
            lambda: query.order("timestamp", desc=True).limit(limit).execute(),
        )
        if not result or not result.data:
            return []
        out: List[dict] = []
        for row in result.data:
            payload = row.get("payload")
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except Exception:
                    continue
            if isinstance(payload, dict):
                payload = dict(payload)
                payload.setdefault("record_id", row.get("id"))
                payload["scope_type"] = row.get("scope_type") or "legacy_unclassified"
                payload["workspace_id"] = row.get("workspace_id")
                out.append(payload)
        return out

    async def save_strategic_plan(self, plan: dict) -> bool:
        """Persist and verify a validated advisory strategic plan.

        Supabase JSONB columns must receive a JSON-compatible Python value.
        Passing json.dumps(...) stores a JSON string scalar, not a JSON
        object, which breaks JSONB key/path queries even though legacy
        readers can decode the string.
        """
        payload = safe(plan)
        if not isinstance(payload, dict):
            log.error("Director DB: strategic plan payload is not an object")
            return False

        result = await self._execute_with_retry(
            "upsert director_strategic_plans",
            lambda: self.supabase.table("director_strategic_plans").upsert({
                "plan_id": plan["plan_id"],
                "objective_id": plan["objective"]["objective_id"],
                "status": "proposed",
                "authority": "none",
                "advisory_only": True,
                "execution_started": False,
                "tasks_created": False,
                "source_context_fingerprint": plan["source_context_fingerprint"],
                "revision_number": int(plan.get("revision_version", 0)),
                "payload": payload,
                "created_at": iso_now(),
                "updated_at": iso_now(),
            }).execute(),
        )
        if result is None:
            return False

        persisted_result = await self._execute_with_retry(
            "verify director_strategic_plans JSONB object",
            lambda: self.supabase.table("director_strategic_plans")
            .select("payload").eq("plan_id", plan["plan_id"]).limit(1).execute(),
        )
        raw_payload = (
            persisted_result.data[0].get("payload")
            if persisted_result and persisted_result.data else None
        )
        if not isinstance(raw_payload, dict) or raw_payload != payload:
            log.error(
                "Director DB: strategic plan JSONB object verification failed "
                "for plan_id=%s",
                plan["plan_id"],
            )
            return False
        return True

    async def has_strategic_plan_admission(self, plan_id: str) -> bool:
        """Fail closed when a proposal has already been admitted to a mission."""
        result = await self._execute_with_retry(
            "check Director strategic plan admission",
            lambda: self.supabase.table("director_mission_admissions")
            .select("plan_id").eq("plan_id", str(plan_id)).limit(1).execute(),
        )
        if result is None:
            raise RuntimeError("strategic_plan_admission_check_unavailable")
        return bool(result.data)

    async def update_strategic_plan(
        self, plan: dict, *, expected_source_context_fingerprint: str,
    ) -> bool:
        """Compare-and-swap a proposal revision without changing its authority."""
        payload = safe(plan)
        if not isinstance(payload, dict) or not payload.get("plan_id"):
            return False
        result = await self._execute_with_retry(
            "atomically revise Director strategic plan",
            lambda: self.supabase.rpc("revise_director_strategic_plan", {
                "p_plan_id": str(plan["plan_id"]),
                "p_expected_source_context_fingerprint": expected_source_context_fingerprint,
                "p_new_source_context_fingerprint": str(plan["source_context_fingerprint"]),
                "p_objective_id": str(plan["objective"]["objective_id"]),
                "p_expected_revision": max(0, int(plan.get("revision_version", 1)) - 1),
                "p_new_revision": int(plan.get("revision_version", 1)),
                "p_payload": payload,
            }).execute(),
        )
        if result is None:
            raise RuntimeError("strategic_plan_revision_persistence_unavailable")
        outcome = result.data
        if isinstance(outcome, list) and outcome:
            outcome = outcome[0]
        if not isinstance(outcome, dict):
            raise RuntimeError("strategic_plan_revision_receipt_unavailable")
        if outcome.get("updated") is not True:
            error = str(outcome.get("error") or "strategic_plan_revision_conflict")
            if error == "strategic_plan_revision_conflict":
                return False
            if error in {"strategic_plan_already_admitted", "strategic_plan_not_revisable"}:
                raise ValueError(error)
            if error == "strategic_plan_not_found":
                raise KeyError(error)
            raise RuntimeError(error)
        persisted = await self.get_strategic_plan(plan["plan_id"])
        return isinstance(persisted, dict) and persisted == payload

    async def get_strategic_plan(self, plan_id: str) -> Optional[dict]:
        result = await self._execute_with_retry(
            "get director_strategic_plans",
            lambda: self.supabase.table("director_strategic_plans")
            .select("payload,revision_number").eq("plan_id", plan_id).limit(1).execute(),
        )
        if not result or not result.data:
            return None
        row = result.data[0]
        payload = row.get("payload")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except (TypeError, ValueError):
                return None
        if isinstance(payload, dict):
            payload = dict(payload)
            payload["revision_version"] = int(row.get("revision_number") or 0)
            return payload
        return None

    async def list_strategic_plans(self, limit: int = 50) -> List[dict]:
        result = await self._execute_with_retry(
            "list director_strategic_plans",
            lambda: self.supabase.table("director_strategic_plans")
            .select("payload,revision_number").order("created_at", desc=True).limit(limit).execute(),
        )
        plans = []
        for row in (result.data or []) if result else []:
            payload = row.get("payload")
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except (TypeError, ValueError):
                    continue
            if isinstance(payload, dict):
                payload = dict(payload)
                payload["revision_version"] = int(row.get("revision_number") or 0)
                plans.append(payload)
        return plans

    async def save_observation(self, observation: Observation) -> None:
        workspace_id = str(observation.workspace_id).strip() if observation.workspace_id else None
        scope_type = "workspace" if workspace_id else observation.scope_type
        if scope_type not in {"platform", "workspace", "legacy_unclassified"}:
            log.error("Director DB: refusing observation with invalid ownership scope")
            return
        if scope_type == "workspace" and not workspace_id:
            log.error("Director DB: refusing workspace observation without workspace_id")
            return
        if scope_type != "workspace" and workspace_id:
            log.error("Director DB: refusing non-workspace observation with workspace_id")
            return
        payload = safe(asdict(observation))
        # Observer loops run repeatedly. Fingerprint an unchanged source state
        # so repeated snapshots can update the existing database-generated row.
        volatile_observation_keys = {
            "timestamp", "observed_at", "updated_at", "generated_at",
            "checked_at", "last_checked_at", "last_observed_at",
            "last_updated_at", "age_seconds", "revision",
            "correlation_id", "request_id", "trace_id", "span_id",
            "duration_ms", "latency_ms", "uptime_seconds",
            "process_uptime_seconds",
        }

        def stable_value(value):
            if isinstance(value, dict):
                return {
                    str(key): stable_value(item)
                    for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
                    if str(key).lower() not in volatile_observation_keys
                }
            if isinstance(value, list):
                return [stable_value(item) for item in value]
            return value

        # Keep changing poll metadata in the stored payload for diagnostics,
        # but exclude it from identity so unchanged health state is upserted.
        fingerprint_payload = stable_value(payload)
        identity = {
            "scope_type": scope_type,
            "workspace_id": workspace_id,
            "source": observation.source,
            "state": fingerprint_payload,
        }
        fingerprint = hashlib.sha256(
            json.dumps(identity, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
        ).hexdigest()
        # The production table uses a BIGINT identity/sequence primary key.
        # Keep the stable fingerprint in JSONB and let PostgreSQL allocate id.
        # First update an existing fingerprint match; otherwise insert a new row.
        # A concurrent first insert can at worst create a duplicate snapshot, but
        # cannot overwrite an unrelated observation or violate the BIGINT contract.
        payload["observation_fingerprint"] = fingerprint

        def persist_observation():
            existing_query = (
                self.supabase.table("director_observations")
                .select("id")
                .eq("scope_type", scope_type)
                .contains("payload", {"observation_fingerprint": fingerprint})
            )
            if workspace_id:
                existing_query = existing_query.eq("workspace_id", workspace_id)
            else:
                existing_query = existing_query.is_("workspace_id", "null")
            existing = existing_query.limit(1).execute()
            rows = getattr(existing, "data", None) or []
            if rows:
                existing_id = rows[0].get("id")
                return (
                    self.supabase.table("director_observations")
                    .update({
                        "payload": payload,
                        "timestamp": iso(observation.timestamp),
                    })
                    .eq("id", existing_id)
                    .execute()
                )
            return self.supabase.table("director_observations").insert({
                "workspace_id": workspace_id,
                "scope_type": scope_type,
                "payload": payload,
                "timestamp": iso(observation.timestamp),
            }).execute()

        result = await self._execute_with_retry(
            "upsert deduplicated director observation",
            persist_observation,
        )
        if result is not None:
            await self._prune_recent_records(
                "director_observations", self.MAX_PERSISTED_OBSERVATIONS,
                scope_type=scope_type, workspace_id=workspace_id,
            )

    async def list_observations(
        self, limit: int = 100, *, workspace_id: Optional[str] = None,
        scope_type: str = "platform",
    ) -> List[dict]:
        """List observations from exactly one ownership scope."""
        if scope_type not in {"platform", "workspace", "legacy_unclassified"}:
            raise ValueError("invalid Director observation scope")
        if scope_type == "workspace" and not (workspace_id and workspace_id.strip()):
            raise ValueError("workspace_id is required for workspace observation reads")
        if scope_type != "workspace" and workspace_id is not None:
            raise ValueError("workspace_id cannot be combined with a non-workspace scope")
        query = self.supabase.table("director_observations").select("*")
        query = query.eq("scope_type", scope_type)
        if scope_type == "workspace":
            query = query.eq("workspace_id", workspace_id.strip())
        result = await self._execute_with_retry(
            "list Director observations by ownership scope",
            lambda: query.order("timestamp", desc=True).limit(limit).execute(),
        )
        return [dict(row) for row in (result.data or [])] if result else []

    async def save_approval(self, task_id: str, approved: bool, actor: str) -> None:
        await self._execute_with_retry(
            "insert into director_approvals",
            lambda: self.supabase.table("director_approvals").upsert({
                "task_id": task_id,
                "approved": approved,
                "actor": actor,
                "timestamp": iso_now(),
            }).execute(),
        )

    async def get_approval(self, task_id: str) -> Optional[dict]:
        result = await self._execute_with_retry(
            "get from director_approvals",
            lambda: self.supabase.table("director_approvals")
            .select("*").eq("task_id", task_id).limit(1).execute(),
        )
        return dict(result.data[0]) if result and result.data else None

    # ──────────────────────────────────────────────────────────────────
    # LEARNING SIGNALS
    # ──────────────────────────────────────────────────────────────────

    async def save_learning(self, entry: dict) -> bool:
        """Persist verified learning and report whether the write was acknowledged."""
        if not isinstance(entry, dict):
            return False
        context = entry.get("context")
        if (
            entry.get("verification_status") != "verified"
            or not isinstance(context, dict)
            or context.get("status") != "verified"
            or entry.get("outcome") != "success"
            or not entry.get("id")
        ):
            log.info("Director DB: rejected non-verified learning record")
            return False
        result = await self._execute_with_retry(
            "insert verified Director learning",
            lambda: self.supabase.table("director_learnings").upsert({
                "id": entry["id"],
                "payload": safe(entry),
                "timestamp": iso_now(),
            }).execute(),
        )
        if result is None:
            return False
        await self._prune_recent_records("director_learnings", self.MAX_PERSISTED_LEARNINGS)
        return True

    async def list_learnings(self, limit: int = 100) -> List[dict]:
        result = await self._execute_with_retry(
            "list from director_learnings",
            lambda: self.supabase.table("director_learnings")
            .select("*").order("timestamp", desc=True).limit(limit).execute(),
        )
        return [dict(row) for row in (result.data or [])] if result else []

    async def list_learnings_since(
        self,
        since: datetime,
        limit: int = 5000,
    ) -> List[dict]:
        """Load learning signals newer than `since`, in chronological order.

        Returns the raw payload dicts as stored. The LearningLoop consumes
        these at Director startup to rebuild in-memory state after a
        process restart — see Director._replay_learning_history.

        The limit is generous (5000) because replay is a rare operation and
        we prefer completeness over a bounded read. If a deployment
        generates more than 5000 signals in the lookback window, replay
        will silently truncate to the most recent entries.
        """
        result = await self._execute_with_retry(
            "list from director_learnings (since)",
            lambda: self.supabase.table("director_learnings")
            .select("id, payload, timestamp")
            .gte("timestamp", iso(since))
            .order("timestamp", desc=False)  # chronological
            .limit(limit)
            .execute(),
        )
        if not result or not result.data:
            return []
        out: List[dict] = []
        for row in result.data:
            payload = row.get("payload")
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except Exception:
                    continue
            if isinstance(payload, dict):
                payload = dict(payload)
                payload.setdefault("id", row.get("id"))
                out.append(payload)
        return out


# ═══════════════════════════════════════════════════════════════════════════

    async def try_acquire_leader_lock(
        self, *, leader_key: str, holder_id: str, ttl_seconds: int
    ) -> bool:
        """Atomically acquire a Director leadership lock via Supabase RPC.

        Returns True if this holder now holds the lock, False if another
        holder already holds it. Fails closed on any error.
        """
        try:
            result = await self._execute_with_retry(
                "try_acquire_director_leadership",
                lambda: self.supabase.rpc("try_acquire_director_leadership", {
                    "p_lock_key": leader_key,
                    "p_holder_id": holder_id,
                    "p_ttl_seconds": max(1, min(86400, int(ttl_seconds))),
                }).execute(),
            )
        except Exception:
            return False
        if result is None or result.data is None:
            return False
        data = result.data
        if isinstance(data, list):
            if not data:
                return False
            data = data[0]
        if isinstance(data, dict):
            return bool(data.get("acquired") is True)
        if isinstance(data, str):
            return data.lower() == "true"
        return bool(data)

    async def release_leader_lock(
        self, *, leader_key: str, holder_id: str
    ) -> bool:
        """Release a Director leadership lock held by this instance.

        Best-effort: ignores errors, since leadership lapses on TTL anyway.
        """
        try:
            result = await self._execute_with_retry(
                "release_director_leadership",
                lambda: self.supabase.rpc("release_director_leadership", {
                    "p_lock_key": leader_key,
                    "p_holder_id": holder_id,
                }).execute(),
            )
        except Exception:
            return False
        if result is None or result.data is None:
            return False
        data = result.data
        if isinstance(data, list):
            if not data:
                return False
            data = data[0]
        if isinstance(data, dict):
            return bool(data.get("released") is True)
        if isinstance(data, bool):
            return data
        return bool(data)

    async def try_renew_leader_lock(
        self, *, leader_key: str, holder_id: str, ttl_seconds: int
    ) -> bool:
        """Renew a Director leadership lock via Supabase RPC.

        Returns True if this holder still holds the lock (or re-acquired it),
        False otherwise. Fails closed on any error.
        """
        try:
            result = await self._execute_with_retry(
                "try_renew_director_leadership",
                lambda: self.supabase.rpc("try_renew_director_leadership", {
                    "p_lock_key": leader_key,
                    "p_holder_id": holder_id,
                    "p_ttl_seconds": max(1, min(86400, int(ttl_seconds))),
                }).execute(),
            )
        except Exception:
            return False
        if result is None or result.data is None:
            return False
        data = result.data
        if isinstance(data, list):
            if not data:
                return False
            data = data[0]
        if isinstance(data, bool):
            return data
        if isinstance(data, dict):
            return bool(data.get("renewed") is True)
        if isinstance(data, str):
            return data.lower() == "true"
        return bool(data)

# IN-MEMORY STORE
# ════════════════════════════════════════════════════════════════════════════

class InMemoryStore:
    """Bounded in-memory store for when Supabase is unavailable.

    All collections are capped and evict oldest entries on overflow. This
    is intentional — the Director must not grow unbounded when running
    without durable storage.
    """

    durable = False

    MAX_TASKS = 500
    MAX_DECISIONS = 200
    MAX_OBSERVATIONS = 500
    MAX_APPROVALS = 200
    MAX_LEARNINGS = 500
    MAX_DECISION_TRACES = 200
    MAX_MEMORY_RECORDS = 2000

    def __init__(self):
        self.tasks: Dict[str, dict] = {}
        self.decisions: deque = deque()
        self.observations: deque = deque(maxlen=self.MAX_OBSERVATIONS)
        self.approvals: Dict[str, dict] = {}
        self.learnings: deque = deque(maxlen=self.MAX_LEARNINGS)
        self.decision_traces: deque = deque()
        self.memory_records: Dict[str, dict] = {}
        self.strategic_plans: Dict[str, dict] = {}
        self.runtime_state: Dict[str, dict] = {}
        self._leader_locks: Dict[str, dict] = {}
        self.mission_admissions: Dict[str, dict] = {}

    async def save_task(self, task: Task) -> bool:
        if len(self.tasks) >= self.MAX_TASKS:
            completed = [
                tid for tid, t in self.tasks.items()
                if t.get("status") in ("completed", "failed", "cancelled")
            ]
            for tid in completed[:100]:
                del self.tasks[tid]
        record = safe(asdict(task))
        record["scope_type"] = "workspace" if task.workspace_id else task.scope_type
        if record["scope_type"] not in {"platform", "workspace", "legacy_unclassified"}:
            return False
        if record["scope_type"] == "workspace" and not task.workspace_id:
            return False
        self.tasks[task.id] = record
        return True

    async def get_task(self, task_id: str) -> Optional[dict]:
        return self.tasks.get(task_id)

    async def get_workspace_task(self, *, task_id: str, workspace_id: str) -> Optional[dict]:
        """Fetch one task only when its canonical in-memory row is workspace-owned."""
        scoped_workspace_id = str(workspace_id or "").strip()
        scoped_task_id = str(task_id or "").strip()
        if not scoped_workspace_id or not scoped_task_id:
            raise ValueError("task_id and workspace_id are required")
        row = self.tasks.get(scoped_task_id)
        if not isinstance(row, dict):
            return None
        if (
            row.get("scope_type") != "workspace"
            or str(row.get("workspace_id") or "") != scoped_workspace_id
            or str(row.get("id") or "") != scoped_task_id
        ):
            return None
        return {
            "id": scoped_task_id,
            "scope_type": "workspace",
            "workspace_id": scoped_workspace_id,
            "status": row.get("status"),
            "payload": row,
        }

    async def list_tasks(
        self, limit: int = 200, *, workspace_id: Optional[str] = None,
        scope_type: str = "platform",
    ) -> List[dict]:
        if scope_type not in {"platform", "workspace", "legacy_unclassified"}:
            raise ValueError("invalid Director task scope")
        if scope_type == "workspace" and not (workspace_id and workspace_id.strip()):
            raise ValueError("workspace_id is required for workspace task reads")
        rows = []
        for row in self.tasks.values():
            row_scope = row.get("scope_type", "platform")
            if row_scope != scope_type:
                continue
            if scope_type == "workspace" and row.get("workspace_id") != workspace_id.strip():
                continue
            rows.append(row)
        return rows[-limit:]

    async def list_workspace_tasks(self, *, workspace_id: str, limit: int = 2000) -> List[dict]:
        """Read canonical task rows for one workspace only, in store row shape."""
        if not (workspace_id and str(workspace_id).strip()):
            raise ValueError("workspace_id is required for workspace task reads")
        scoped_workspace_id = str(workspace_id).strip()
        # The graph projection requests one look-ahead row to expose truncation.
        bounded_limit = max(1, min(int(limit), 2001))
        rows = [
            {
                "id": row.get("id"),
                "scope_type": row.get("scope_type", "platform"),
                "workspace_id": row.get("workspace_id"),
                "status": row.get("status"),
                "payload": row,
            }
            for row in self.tasks.values()
            if row.get("scope_type") == "workspace"
            and str(row.get("workspace_id") or "").strip() == scoped_workspace_id
        ]
        return rows[-bounded_limit:]

    async def list_approved_workspace_tasks(self, limit: int = 5000) -> List[dict]:
        """Internal recovery scan; returns only approved tenant task rows."""
        rows = [
            row for row in self.tasks.values()
            if row.get("scope_type") == "workspace" and row.get("status") == Status.APPROVED.value
        ]
        return rows[-max(1, min(int(limit), 5000)):]

    @staticmethod
    def _prune_scoped_deque(
        rows: deque, *, max_rows: int, scope_field: str,
        scope_type: str, workspace_id: Optional[str],
    ) -> None:
        matching = [
            row for row in rows
            if str(row.get(scope_field) or "legacy_unclassified") == scope_type
            and (str(row.get("workspace_id") or "").strip() or None) == workspace_id
        ]
        while len(matching) > max_rows:
            oldest = matching.pop(0)
            rows.remove(oldest)

    async def save_decision(self, decision: Decision) -> None:
        payload = safe(asdict(decision))
        record_scope = str(payload.get("record_scope") or "legacy_unclassified")
        workspace_id = str(payload.get("workspace_id") or "").strip() or None
        if record_scope not in {"platform", "workspace", "legacy_unclassified"}:
            raise ValueError("invalid Director decision scope")
        if (record_scope == "workspace") != bool(workspace_id):
            raise ValueError("Director decision workspace ownership is inconsistent")
        payload["record_scope"] = record_scope
        payload["workspace_id"] = workspace_id
        self.decisions.append(payload)
        self._prune_scoped_deque(
            self.decisions, max_rows=self.MAX_DECISIONS,
            scope_field="record_scope", scope_type=record_scope,
            workspace_id=workspace_id,
        )

    async def list_decisions(
        self, limit: int = 100, *, scope_type: str = "platform",
        workspace_id: Optional[str] = None,
    ) -> List[dict]:
        if scope_type not in {"platform", "workspace", "legacy_unclassified"}:
            raise ValueError("invalid Director decision scope")
        if scope_type == "workspace" and not (workspace_id and workspace_id.strip()):
            raise ValueError("workspace_id is required for workspace decision reads")
        rows = [
            row for row in self.decisions
            if row.get("record_scope") == scope_type
            and (scope_type != "workspace" or row.get("workspace_id") == workspace_id.strip())
        ]
        return rows[-limit:]

    async def save_decision_trace(self, trace: dict) -> bool:
        if not isinstance(trace, dict) or not trace.get("trace_id"):
            return False
        scope = _cognition_scope_fields(trace)
        if scope is None:
            return False
        scope_type, workspace_id = scope
        payload = safe(trace)
        payload["scope_type"] = scope_type
        payload["workspace_id"] = workspace_id
        self.decision_traces.append(payload)
        self._prune_scoped_deque(
            self.decision_traces, max_rows=self.MAX_DECISION_TRACES,
            scope_field="scope_type", scope_type=scope_type,
            workspace_id=workspace_id,
        )
        return True

    async def list_decision_traces(
        self, limit: int = 200, *, scope_type: str = "platform",
        workspace_id: Optional[str] = None,
    ) -> List[dict]:
        if scope_type not in {"platform", "workspace", "legacy_unclassified"}:
            raise ValueError("invalid Director trace scope")
        if scope_type == "workspace" and not (workspace_id and workspace_id.strip()):
            raise ValueError("workspace_id is required for workspace trace reads")
        rows = [
            row for row in self.decision_traces
            if row.get("scope_type") == scope_type
            and (scope_type != "workspace" or row.get("workspace_id") == workspace_id.strip())
        ]
        return rows[-limit:][::-1]

    async def save_runtime_state(
        self, key: str, value: dict, *, updated_by: str = "",
    ) -> bool:
        state_key = str(key or "").strip()
        if not state_key or not isinstance(value, dict):
            return False
        payload = safe(value)
        payload["updated_by"] = str(updated_by or "")[:200]
        self.runtime_state[state_key] = payload
        return True

    async def get_runtime_state(self, key: str) -> Optional[dict]:
        value = self.runtime_state.get(str(key or "").strip())
        return dict(value) if isinstance(value, dict) else None

    async def save_memory_record(self, record: dict) -> bool:
        if not isinstance(record, dict) or not record.get("record_id"):
            return False
        scope = _cognition_scope_fields(record)
        if scope is None:
            return False
        scope_type, workspace_id = scope
        payload = safe(record)
        payload["scope_type"] = scope_type
        payload["workspace_id"] = workspace_id
        self.memory_records[record["record_id"]] = payload
        matching_ids = [
            record_id for record_id, item in self.memory_records.items()
            if item.get("scope_type") == scope_type
            and (str(item.get("workspace_id") or "").strip() or None) == workspace_id
        ]
        while len(matching_ids) > self.MAX_MEMORY_RECORDS:
            oldest_id = matching_ids.pop(0)
            self.memory_records.pop(oldest_id, None)
        return True

    async def list_memory_records(
        self, limit: int = 2000, *, scope_type: str = "platform",
        workspace_id: Optional[str] = None,
    ) -> List[dict]:
        if scope_type not in {"platform", "workspace", "legacy_unclassified"}:
            raise ValueError("invalid Director memory scope")
        if scope_type == "workspace" and not (workspace_id and workspace_id.strip()):
            raise ValueError("workspace_id is required for workspace memory reads")
        rows = [
            record for record in self.memory_records.values()
            if record.get("scope_type") == scope_type
            and (scope_type != "workspace" or record.get("workspace_id") == workspace_id.strip())
        ]
        return [safe(record) for record in rows[-limit:][::-1]]

    MAX_STRATEGIC_PLANS = 100

    async def save_strategic_plan(self, plan: dict) -> bool:
        self.strategic_plans[plan["plan_id"]] = safe(plan)
        while len(self.strategic_plans) > self.MAX_STRATEGIC_PLANS:
            self.strategic_plans.pop(next(iter(self.strategic_plans)))
        return True

    async def has_strategic_plan_admission(self, plan_id: str) -> bool:
        admissions = getattr(self, "mission_admissions", {})
        return any(
            isinstance(item, dict) and str(item.get("plan_id") or "") == str(plan_id)
            for item in admissions.values()
        )

    async def update_strategic_plan(
        self, plan: dict, *, expected_source_context_fingerprint: str,
    ) -> bool:
        current = self.strategic_plans.get(str(plan.get("plan_id") or ""))
        if not isinstance(current, dict):
            return False
        if current.get("source_context_fingerprint") != expected_source_context_fingerprint:
            return False
        expected_revision = max(0, int(plan.get("revision_version", 1)) - 1)
        if int(current.get("revision_version", 0)) != expected_revision:
            return False
        self.strategic_plans[plan["plan_id"]] = safe(plan)
        return True

    async def get_strategic_plan(self, plan_id: str) -> Optional[dict]:
        plan = self.strategic_plans.get(plan_id)
        return safe(plan) if plan is not None else None

    async def list_strategic_plans(self, limit: int = 50) -> List[dict]:
        return [safe(plan) for plan in list(self.strategic_plans.values())[-limit:][::-1]]

    async def save_observation(self, observation: Observation) -> None:
        self.observations.append(safe(asdict(observation)))

    async def list_observations(
        self, limit: int = 100, *, workspace_id: Optional[str] = None,
        scope_type: str = "platform",
    ) -> List[dict]:
        if scope_type not in {"platform", "workspace", "legacy_unclassified"}:
            raise ValueError("invalid Director observation scope")
        if scope_type == "workspace" and not (workspace_id and workspace_id.strip()):
            raise ValueError("workspace_id is required for workspace observation reads")
        if scope_type != "workspace" and workspace_id is not None:
            raise ValueError("workspace_id cannot be combined with a non-workspace scope")
        rows = []
        for row in self.observations:
            row_scope = row.get("scope_type", "platform")
            if row_scope != scope_type:
                continue
            if scope_type == "workspace" and row.get("workspace_id") != workspace_id.strip():
                continue
            rows.append(row)
        return rows[-limit:]

    async def save_approval(self, task_id: str, approved: bool, actor: str) -> None:
        if len(self.approvals) >= self.MAX_APPROVALS:
            oldest = list(self.approvals.keys())[:100]
            for key in oldest:
                del self.approvals[key]
        self.approvals[task_id] = {
            "task_id": task_id,
            "approved": approved,
            "actor": actor,
            "timestamp": iso_now(),
        }

    async def get_approval(self, task_id: str) -> Optional[dict]:
        return self.approvals.get(task_id)

    async def save_learning(self, entry: dict) -> bool:
        context = entry.get("context") if isinstance(entry, dict) else None
        if (
            not isinstance(entry, dict)
            or entry.get("verification_status") != "verified"
            or not isinstance(context, dict)
            or context.get("status") != "verified"
            or entry.get("outcome") != "success"
            or not entry.get("id")
        ):
            return False
        self.learnings.append(entry)
        return True

    async def list_learnings(self, limit: int = 100) -> List[dict]:
        return list(self.learnings)[-limit:]

    async def list_learnings_since(
        self,
        since: datetime,
        limit: int = 5000,
    ) -> List[dict]:
        """In-memory equivalent of AsyncSupabaseStore.list_learnings_since.

        The in-memory store does not persist across restarts, so this is
        primarily useful in tests and in local dev where the Director is
        booted without a Supabase client. Filters on the entry's
        `timestamp` field when present; entries without one are included
        (they are almost certainly recent).
        """
        cutoff = iso(since)
        out: List[dict] = []
        for entry in self.learnings:
            ts = entry.get("timestamp")
            if ts is None or str(ts) >= cutoff:
                out.append(entry)
        return out[-limit:]



    async def try_acquire_leader_lock(
        self, *, leader_key: str, holder_id: str, ttl_seconds: int
    ) -> bool:
        """Atomically acquire a Director leadership lock in the in-memory store.

        Returns True if this holder now holds the lock, False otherwise.
        Fails closed on any error.
        """
        try:
            holder_id = str(holder_id)
            ttl = max(1, int(ttl_seconds))
            now = __import__("time").time()
            existing = self._leader_locks.get(leader_key)
            if existing and existing.get("expires_at", 0) > now:
                return False
            self._leader_locks[leader_key] = {
                "holder_id": holder_id,
                "expires_at": now + ttl,
            }
            return True
        except Exception:
            return False

    async def try_renew_leader_lock(
        self, *, leader_key: str, holder_id: str, ttl_seconds: int
    ) -> bool:
        """Renew only a live in-memory lease owned by this holder."""
        try:
            import time as _time
            existing = self._leader_locks.get(leader_key)
            now = _time.time()
            if (
                not existing
                or existing.get("holder_id") != str(holder_id)
                or existing.get("expires_at", 0) <= now
            ):
                return False
            existing["expires_at"] = now + max(1, min(86400, int(ttl_seconds)))
            return True
        except Exception:
            return False

    async def release_leader_lock(
        self, *, leader_key: str, holder_id: str
    ) -> bool:
        """Release only the lease owned by this holder."""
        try:
            existing = self._leader_locks.get(leader_key)
            if existing and existing.get("holder_id") == str(holder_id):
                del self._leader_locks[leader_key]
                return True
            return False
        except Exception:
            return False
__all__ = [
    "AsyncSupabaseStore",
    "InMemoryStore",
]
