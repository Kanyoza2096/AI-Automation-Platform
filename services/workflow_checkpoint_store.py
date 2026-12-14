"""Persistence adapter for durable workflow checkpoints.

The store is intentionally small. It owns load/create/compare-and-set for the
``workflow_checkpoints`` table. All resume policy lives in
``workflows.checkpointing`` so the store cannot accidentally start a workflow
from the wrong place.
"""

from __future__ import annotations

import asyncio
import copy
import logging
from datetime import datetime, timezone
from typing import Any, Optional

from models.workflow_checkpoint import WorkflowCheckpoint

logger = logging.getLogger("kanyoza.services.workflow_checkpoint_store")

TABLE = "workflow_checkpoints"


class CheckpointStoreError(RuntimeError):
    """The durable checkpoint store is unavailable or returned an unusable row."""


class CheckpointConflict(RuntimeError):
    """A compare-and-set lost a race with another worker."""


class WorkflowCheckpointStore:
    def __init__(
        self,
        supabase_client=None,
        *,
        allow_in_memory: bool = False,
    ) -> None:
        self._db = supabase_client
        self._allow_in_memory = allow_in_memory
        self._memory: dict[tuple[str, str, str], WorkflowCheckpoint] = {}
        self._lock = asyncio.Lock()

    # ── Availability ──────────────────────────────────────────────────

    def _ensure_available(self) -> None:
        if self._db is not None:
            return
        if self._allow_in_memory:
            return
        raise CheckpointStoreError(
            "Durable workflow checkpoint store requires a database client"
        )

    @staticmethod
    def _key(
        workspace_id: str, automation_job_id: str, workflow_name: str
    ) -> tuple[str, str, str]:
        return (
            str(workspace_id or ""),
            str(automation_job_id or ""),
            str(workflow_name or ""),
        )

    # ── Load ──────────────────────────────────────────────────────────

    async def load(
        self,
        *,
        workspace_id: str,
        automation_job_id: str,
        brand_id: str,
        workflow_name: str,
    ) -> Optional[WorkflowCheckpoint]:
        self._ensure_available()
        if not workspace_id or not automation_job_id or not brand_id or not workflow_name:
            raise CheckpointStoreError("Checkpoint lookup requires job, brand, workspace and workflow identity")

        if self._db is None:
            async with self._lock:
                return copy.deepcopy(
                    self._memory.get(
                        self._key(workspace_id, automation_job_id, workflow_name)
                    )
                )

        def _query():
            return (
                self._db.table(TABLE)
                .select("*")
                .eq("workspace_id", workspace_id)
                .eq("automation_job_id", automation_job_id)
                .eq("brand_id", brand_id)
                .eq("workflow_name", workflow_name)
                .limit(1)
                .execute()
            )

        try:
            result = await asyncio.to_thread(_query)
            rows = getattr(result, "data", None) or []
            if not rows:
                return None
            return WorkflowCheckpoint(**dict(rows[0]))
        except Exception as exc:
            raise CheckpointStoreError(f"Checkpoint load failed: {exc}") from exc

    # ── Create ────────────────────────────────────────────────────────

    async def create(self, checkpoint: WorkflowCheckpoint) -> WorkflowCheckpoint:
        self._ensure_available()
        key = self._key(
            checkpoint.workspace_id,
            checkpoint.automation_job_id,
            checkpoint.workflow_name,
        )

        if self._db is None:
            async with self._lock:
                if key in self._memory:
                    raise CheckpointConflict("Checkpoint already exists")
                stored = copy.deepcopy(checkpoint)
                self._memory[key] = stored
                return copy.deepcopy(stored)

        row = checkpoint.to_db_dict()

        def _insert():
            return self._db.table(TABLE).insert(row).execute()

        try:
            result = await asyncio.to_thread(_insert)
            rows = getattr(result, "data", None) or []
            if rows:
                return WorkflowCheckpoint(**dict(rows[0]))
            raise CheckpointStoreError("Checkpoint insert returned no row")
        except CheckpointStoreError:
            raise
        except Exception as exc:
            text = str(exc).lower()
            if "duplicate" in text or "unique" in text or "23505" in text:
                raise CheckpointConflict("Checkpoint already exists") from exc
            raise CheckpointStoreError(f"Checkpoint create failed: {exc}") from exc

    # ── Compare-and-set ───────────────────────────────────────────────

    async def cas_update(
        self,
        checkpoint: WorkflowCheckpoint,
        *,
        expected_version: int,
        fields: dict[str, Any],
    ) -> WorkflowCheckpoint:
        """Apply *fields* only while the stored version is *expected_version*.

        A single-row UPDATE with a version predicate is atomic in PostgreSQL.
        The returned row is authoritative. Losing the race raises
        ``CheckpointConflict``; callers must hold, not retry with a stale view.
        """
        self._ensure_available()
        key = self._key(
            checkpoint.workspace_id,
            checkpoint.automation_job_id,
            checkpoint.workflow_name,
        )
        now = datetime.now(timezone.utc)
        update = copy.deepcopy(fields)
        update["version"] = int(expected_version) + 1
        update["updated_at"] = now.isoformat()
        update["checkpointed_at"] = now.isoformat()

        if self._db is None:
            async with self._lock:
                current = self._memory.get(key)
                if current is None:
                    raise CheckpointConflict("Checkpoint disappeared")
                if current.version != int(expected_version):
                    raise CheckpointConflict(
                        f"Checkpoint version moved {current.version} != {expected_version}"
                    )
                merged = current.model_dump(mode="python")
                merged.update(update)
                merged["version"] = int(expected_version) + 1
                merged["updated_at"] = now
                merged["checkpointed_at"] = now
                stored = WorkflowCheckpoint(**merged)
                self._memory[key] = stored
                return copy.deepcopy(stored)

        def _update():
            return (
                self._db.table(TABLE)
                .update(update)
                .eq("checkpoint_id", checkpoint.checkpoint_id)
                .eq("workspace_id", checkpoint.workspace_id)
                .eq("automation_job_id", checkpoint.automation_job_id)
                .eq("workflow_name", checkpoint.workflow_name)
                .eq("version", int(expected_version))
                .execute()
            )

        try:
            result = await asyncio.to_thread(_update)
            rows = getattr(result, "data", None) or []
            if not rows:
                raise CheckpointConflict(
                    "Checkpoint compare-and-set lost; another worker advanced it"
                )
            return WorkflowCheckpoint(**dict(rows[0]))
        except CheckpointConflict:
            raise
        except Exception as exc:
            raise CheckpointStoreError(f"Checkpoint update failed: {exc}") from exc

    # ── Listing (operational visibility) ──────────────────────────────

    async def list_for_job(
        self, *, workspace_id: str, automation_job_id: str, limit: int = 10
    ) -> list[WorkflowCheckpoint]:
        self._ensure_available()
        if not workspace_id or not automation_job_id:
            return []
        limit = max(1, min(int(limit), 50))

        if self._db is None:
            async with self._lock:
                rows = [
                    copy.deepcopy(value)
                    for (ws, job, _name), value in self._memory.items()
                    if ws == workspace_id and job == automation_job_id
                ]
            return rows[:limit]

        def _query():
            return (
                self._db.table(TABLE)
                .select("*")
                .eq("workspace_id", workspace_id)
                .eq("automation_job_id", automation_job_id)
                .order("updated_at", desc=True)
                .limit(limit)
                .execute()
            )

        try:
            result = await asyncio.to_thread(_query)
            return [WorkflowCheckpoint(**dict(row)) for row in (getattr(result, "data", None) or [])]
        except Exception as exc:
            raise CheckpointStoreError(f"Checkpoint listing failed: {exc}") from exc


def build_workflow_checkpoint_store(
    supabase_client=None, *, allow_in_memory: bool = False
) -> WorkflowCheckpointStore:
    if supabase_client is None:
        try:
            from services.supabase import supabase_service

            supabase_client = (
                supabase_service.service_client or supabase_service.client
            )
        except Exception:
            supabase_client = None
    return WorkflowCheckpointStore(
        supabase_client=supabase_client,
        allow_in_memory=allow_in_memory,
    )


__all__ = [
    "CheckpointStoreError",
    "CheckpointConflict",
    "WorkflowCheckpointStore",
    "build_workflow_checkpoint_store",
]
