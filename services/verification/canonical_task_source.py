"""Canonical task source for the standalone verifier.

The verifier must not accept a producer's description of what it was asked to
do. This adapter reads the task and mission aggregate that Director committed,
proves the task belongs to the requested workspace and mission, and derives the
producer identity from Director's own task-result record rather than from any
engine-supplied field.

The reader is a narrow, read-only interface. The PostgreSQL implementation uses
the verifier's dedicated workspace-bound login and therefore fails closed when
that login lacks the explicit SELECT privileges documented in
``docs/NATIVE_KDO_VERIFICATION_ENGINE.md``.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import os
from dataclasses import dataclass
from typing import Any, Mapping, Protocol

from .db_boundary import (
    WorkspaceDatabaseBoundaryError,
    assert_read_only_transaction,
    assert_workspace_bound_verification_login,
)
from .engine import VerificationTask

MAX_OBJECTIVE_CHARS = 2000
MAX_ID_CHARS = 200


class CanonicalTaskSourceError(RuntimeError):
    """The canonical Director task could not be read or trusted."""


class CanonicalTaskReader(Protocol):
    async def read_task(
        self, *, workspace_id: str, mission_id: str, task_id: str
    ) -> Mapping[str, Any] | None: ...

    async def read_mission(
        self, *, workspace_id: str, mission_id: str
    ) -> Mapping[str, Any] | None: ...


def _text(value: Any) -> str:
    return str(value or "").strip()


def _mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise CanonicalTaskSourceError("canonical_task_json_invalid") from exc
        if isinstance(parsed, Mapping):
            return dict(parsed)
    return {}


def _sequence(value: Any) -> tuple[Any, ...]:
    if isinstance(value, (list, tuple)):
        return tuple(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise CanonicalTaskSourceError("canonical_task_json_invalid") from exc
        if isinstance(parsed, (list, tuple)):
            return tuple(parsed)
    return ()


@dataclass(frozen=True)
class DirectorCanonicalTaskSource:
    """Read one completed Director task from committed mission state."""

    reader: CanonicalTaskReader

    async def load_task(
        self, *, workspace_id: str, mission_id: str, task_id: str
    ) -> VerificationTask:
        workspace = _text(workspace_id)
        mission = _text(mission_id)
        task = _text(task_id)
        if not workspace or not mission or not task:
            raise CanonicalTaskSourceError("canonical_task_scope_required")
        for value in (workspace, mission, task):
            if len(value) > MAX_ID_CHARS:
                raise CanonicalTaskSourceError("canonical_task_identifier_too_long")

        try:
            task_row = self.reader.read_task(
                workspace_id=workspace, mission_id=mission, task_id=task
            )
            if inspect.isawaitable(task_row):
                task_row = await task_row
            mission_row = self.reader.read_mission(
                workspace_id=workspace, mission_id=mission
            )
            if inspect.isawaitable(mission_row):
                mission_row = await mission_row
        except CanonicalTaskSourceError:
            raise
        except Exception as exc:
            raise CanonicalTaskSourceError("canonical_task_source_unavailable") from exc

        if not isinstance(task_row, Mapping) or not isinstance(mission_row, Mapping):
            raise CanonicalTaskSourceError("canonical_task_not_found")

        return self._build_task(
            workspace_id=workspace,
            mission_id=mission,
            task_id=task,
            task_row=task_row,
            mission_row=mission_row,
        )

    @staticmethod
    def _build_task(
        *,
        workspace_id: str,
        mission_id: str,
        task_id: str,
        task_row: Mapping[str, Any],
        mission_row: Mapping[str, Any],
    ) -> VerificationTask:
        if (
            _text(mission_row.get("mission_id")) != mission_id
            or _text(mission_row.get("workspace_id")) != workspace_id
            or _text(mission_row.get("scope_type")) != "workspace"
        ):
            raise CanonicalTaskSourceError("canonical_mission_scope_mismatch")

        snapshot = _mapping(mission_row.get("state_snapshot"))
        mission_task_ids = {_text(value) for value in _sequence(mission_row.get("task_ids"))}
        if mission_task_ids and task_id not in mission_task_ids:
            raise CanonicalTaskSourceError("canonical_task_not_in_mission")

        if (
            _text(task_row.get("id")) != task_id
            or _text(task_row.get("workspace_id")) != workspace_id
            or _text(task_row.get("scope_type")) != "workspace"
        ):
            raise CanonicalTaskSourceError("canonical_task_scope_mismatch")

        payload = _mapping(task_row.get("payload"))
        payload_task_id = _text(payload.get("id")) or _text(payload.get("task_id"))
        if (
            payload_task_id != task_id
            or _text(payload.get("mission_id")) != mission_id
            or _text(payload.get("workspace_id")) != workspace_id
            or _text(payload.get("scope_type")) != "workspace"
        ):
            raise CanonicalTaskSourceError("canonical_task_payload_scope_mismatch")

        status = _text(task_row.get("status"))
        if status != "completed" or _text(payload.get("status")) != status:
            raise CanonicalTaskSourceError("canonical_task_not_completed")

        task_status = _mapping(snapshot.get("task_status"))
        if _text(task_status.get(task_id)) != "completed":
            raise CanonicalTaskSourceError("canonical_mission_task_state_mismatch")

        objective = _text(payload.get("description"))
        if not objective:
            raise CanonicalTaskSourceError("canonical_task_objective_required")
        if len(objective) > MAX_OBJECTIVE_CHARS:
            raise CanonicalTaskSourceError("canonical_task_objective_too_long")

        task_results = _mapping(snapshot.get("task_results"))
        result = _mapping(task_results.get(task_id))
        producer = _text(result.get("engine_id")) or _text(result.get("agent_id"))
        if not producer:
            raise CanonicalTaskSourceError("canonical_task_producer_required")
        if len(producer) > MAX_ID_CHARS:
            raise CanonicalTaskSourceError("canonical_task_producer_too_long")

        return VerificationTask(
            workspace_id=workspace_id,
            mission_id=mission_id,
            task_id=task_id,
            producer_id=producer,
            objective=objective,
        )


TASK_QUERY = """SELECT id, workspace_id, scope_type, status, payload
      FROM public.director_tasks
     WHERE id = %s AND workspace_id = %s AND scope_type = 'workspace'"""

MISSION_QUERY = """SELECT mission_id, scope_type, workspace_id, status, task_ids, state_snapshot
      FROM public.director_missions
     WHERE mission_id = %s AND workspace_id = %s AND scope_type = 'workspace'"""


class PostgresMissionTaskReader:
    """Read-only PostgreSQL reader for canonical Director task state.

    Runs under the verifier's dedicated, workspace-bound login. Requires
    explicit SELECT privileges on ``director_tasks`` and ``director_missions``
    for that workspace; those grants are an operator provisioning step and are
    not applied by this repository.
    """

    def __init__(
        self,
        *,
        connection_factory: Any = None,
        database_url: str | None = None,
        connect_timeout: int = 5,
    ) -> None:
        self._database_url = _text(
            database_url
            if database_url is not None
            else os.getenv("KDO_VERIFICATION_DATABASE_URL", "")
        )
        if connection_factory is None and not self._database_url:
            raise CanonicalTaskSourceError(
                "KDO_VERIFICATION_DATABASE_URL is required; no privileged fallback is permitted"
            )
        self._connection_factory = connection_factory
        self._connect_timeout = max(1, min(int(connect_timeout), 30))

    def _connect(self):
        if self._connection_factory is not None:
            return self._connection_factory()
        try:
            import psycopg
            return psycopg.connect(
                self._database_url,
                connect_timeout=self._connect_timeout,
                application_name="kdo-verification-source-read",
            )
        except Exception as exc:
            raise CanonicalTaskSourceError(
                "restricted verification database connection unavailable"
            ) from exc

    async def read_task(
        self, *, workspace_id: str, mission_id: str, task_id: str
    ) -> Mapping[str, Any] | None:
        return await asyncio.to_thread(
            self._read_one,
            TASK_QUERY,
            (task_id, workspace_id),
            workspace_id,
            self._normalize_task,
        )

    async def read_mission(
        self, *, workspace_id: str, mission_id: str
    ) -> Mapping[str, Any] | None:
        return await asyncio.to_thread(
            self._read_one,
            MISSION_QUERY,
            (mission_id, workspace_id),
            workspace_id,
            self._normalize_mission,
        )

    def _read_one(
        self, query: str, params: tuple[Any, ...], workspace_id: str, normalize: Any
    ):
        connection = self._connect()
        try:
            with connection:
                with connection.cursor() as cursor:
                    try:
                        assert_read_only_transaction(cursor)
                        assert_workspace_bound_verification_login(cursor, workspace_id)
                    except WorkspaceDatabaseBoundaryError as exc:
                        raise CanonicalTaskSourceError(str(exc)) from exc
                    cursor.execute(query, params)
                    row = cursor.fetchone()
        finally:
            connection.close()
        if not row:
            return None
        return normalize(row)

    @staticmethod
    def _normalize_task(row: Any) -> Mapping[str, Any]:
        return {
            "id": row[0],
            "workspace_id": row[1],
            "scope_type": row[2],
            "status": row[3],
            "payload": row[4],
        }

    @staticmethod
    def _normalize_mission(row: Any) -> Mapping[str, Any]:
        return {
            "mission_id": row[0],
            "scope_type": row[1],
            "workspace_id": row[2],
            "status": row[3],
            "task_ids": row[4],
            "state_snapshot": row[5],
        }


__all__ = [
    "CanonicalTaskReader",
    "CanonicalTaskSourceError",
    "DirectorCanonicalTaskSource",
    "MISSION_QUERY",
    "PostgresMissionTaskReader",
    "TASK_QUERY",
]
