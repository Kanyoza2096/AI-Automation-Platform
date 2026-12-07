"""Durable, workspace-scoped heartbeat reporting for the KDO Engineering Worker."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Callable, Mapping


class EngineeringWorkerHeartbeatError(RuntimeError):
    """A worker heartbeat could not be persisted or read."""


class PostgresEngineeringWorkerHeartbeatStore:
    TABLE = "public.kdo_engineering_worker_heartbeats"

    def __init__(self, connection_factory: Callable[[], Any]) -> None:
        if not callable(connection_factory):
            raise EngineeringWorkerHeartbeatError("postgres_connection_factory_required")
        self._connect = connection_factory

    def record(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        worker_id: str,
        worker_status: str,
        runtime_provider: str,
        runtime_status: str,
        execution_mode: str,
        runtime_checked_at: datetime | None,
        started_at: datetime | None,
        stopped_at: datetime | None,
        last_job_id: str | None = None,
        last_job_result_at: datetime | None = None,
        last_error_code: str | None = None,
        runtime_metadata: Mapping[str, Any] | None = None,
    ) -> None:
        if not all(isinstance(value, str) and value.strip() for value in (
            tenant_id, workspace_id, worker_id,
        )):
            raise EngineeringWorkerHeartbeatError("heartbeat_scope_and_worker_required")
        if worker_status not in {"starting", "running", "stopped", "failed"}:
            raise EngineeringWorkerHeartbeatError("heartbeat_worker_status_invalid")
        if runtime_provider not in {"daytona", "docker", "unknown"}:
            raise EngineeringWorkerHeartbeatError("heartbeat_runtime_provider_invalid")
        if runtime_status not in {"ready", "unavailable", "disabled"}:
            raise EngineeringWorkerHeartbeatError("heartbeat_runtime_status_invalid")
        if execution_mode not in {"remote", "docker", "unknown"}:
            raise EngineeringWorkerHeartbeatError("heartbeat_execution_mode_invalid")
        metadata = dict(runtime_metadata or {})
        # This allowlist intentionally excludes API keys, DSNs, tokens, and
        # arbitrary environment values from durable operational telemetry.
        allowed_metadata = {
            key: metadata[key]
            for key in ("image_ref", "sdk_version", "runtime_region")
            if isinstance(metadata.get(key), str) and metadata[key].strip()
        }
        connection = cursor = None
        try:
            connection = self._connect()
            cursor = connection.cursor()
            cursor.execute(
                f"""INSERT INTO {self.TABLE} (
                    tenant_id, workspace_id, worker_id, worker_status,
                    runtime_provider, runtime_status, execution_mode,
                    runtime_checked_at, last_heartbeat_at, started_at, stopped_at,
                    last_job_id, last_job_result_at, last_error_code, runtime_metadata
                ) VALUES (
                    %s,%s,%s,%s,%s,%s,%s,%s,NOW(),%s,%s,%s,%s,%s,%s::jsonb
                )
                ON CONFLICT (tenant_id, workspace_id, worker_id) DO UPDATE SET
                    worker_status=EXCLUDED.worker_status,
                    runtime_provider=EXCLUDED.runtime_provider,
                    runtime_status=EXCLUDED.runtime_status,
                    execution_mode=EXCLUDED.execution_mode,
                    runtime_checked_at=EXCLUDED.runtime_checked_at,
                    last_heartbeat_at=NOW(),
                    started_at=COALESCE(EXCLUDED.started_at, {self.TABLE}.started_at),
                    stopped_at=EXCLUDED.stopped_at,
                    last_job_id=COALESCE(EXCLUDED.last_job_id, {self.TABLE}.last_job_id),
                    last_job_result_at=COALESCE(EXCLUDED.last_job_result_at, {self.TABLE}.last_job_result_at),
                    last_error_code=EXCLUDED.last_error_code,
                    runtime_metadata=EXCLUDED.runtime_metadata""",
                (
                    tenant_id, workspace_id, worker_id, worker_status,
                    runtime_provider, runtime_status, execution_mode,
                    runtime_checked_at, started_at, stopped_at,
                    last_job_id, last_job_result_at, last_error_code,
                    json.dumps(allowed_metadata, sort_keys=True, separators=(",", ":")),
                ),
            )
            connection.commit()
        except EngineeringWorkerHeartbeatError:
            if connection is not None:
                connection.rollback()
            raise
        except Exception as exc:
            if connection is not None:
                try:
                    connection.rollback()
                except Exception:
                    pass
            raise EngineeringWorkerHeartbeatError("worker_heartbeat_write_failed") from exc
        finally:
            if cursor is not None:
                try:
                    cursor.close()
                except Exception:
                    pass
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass

    def latest_for_workspace(
        self, *, tenant_id: str, workspace_id: str,
    ) -> dict[str, Any] | None:
        connection = cursor = None
        try:
            connection = self._connect()
            cursor = connection.cursor()
            cursor.execute(
                f"""SELECT worker_id, worker_status, runtime_provider, runtime_status,
                           execution_mode, runtime_checked_at, last_heartbeat_at,
                           started_at, stopped_at, last_job_id, last_job_result_at,
                           last_error_code, runtime_metadata
                    FROM {self.TABLE}
                    WHERE tenant_id=%s AND workspace_id=%s
                    ORDER BY last_heartbeat_at DESC
                    LIMIT 1""",
                (tenant_id, workspace_id),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            names = [getattr(column, "name", None) or column[0] for column in cursor.description]
            result = dict(zip(names, row))
            metadata = result.get("runtime_metadata")
            if isinstance(metadata, str):
                metadata = json.loads(metadata or "{}")
            result["runtime_metadata"] = metadata if isinstance(metadata, dict) else {}
            return result
        except Exception as exc:
            raise EngineeringWorkerHeartbeatError("worker_heartbeat_read_failed") from exc
        finally:
            if cursor is not None:
                try:
                    cursor.close()
                except Exception:
                    pass
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass
