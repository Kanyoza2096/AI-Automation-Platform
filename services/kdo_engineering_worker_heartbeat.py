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
                f"""INSERT INTO {self.TABLE} AS existing (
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
                    started_at=COALESCE(EXCLUDED.started_at, existing.started_at),
                    stopped_at=EXCLUDED.stopped_at,
                    last_job_id=COALESCE(EXCLUDED.last_job_id, existing.last_job_id),
                    last_job_result_at=COALESCE(EXCLUDED.last_job_result_at, existing.last_job_result_at),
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


def heartbeat_evidence_from_row(
    row: Mapping[str, Any] | None,
    *,
    expected_tenant_id: str,
    expected_workspace_id: str,
    expected_worker_id: str,
    max_age_seconds: float = 30.0,
    runtime_max_age_seconds: float | None = None,
    now: datetime | None = None,
) -> Any:
    """Project a durable worker heartbeat row into readiness evidence.

    The durable row is authoritative only when tenant, workspace, worker and
    runtime readiness all match the expected scope and both the heartbeat and
    the bounded runtime check are fresh.
    """
    from services.worker_heartbeat import HeartbeatEvidence, HeartbeatStatus

    current = now or datetime.now(timezone.utc)
    if row is None:
        return HeartbeatEvidence(
            status=HeartbeatStatus.MISSING,
            path="postgres:kdo_engineering_worker_heartbeats",
            max_age_seconds=max_age_seconds,
            reason="durable_heartbeat_missing",
        )
    if (
        str(row.get("tenant_id") or "") != expected_tenant_id
        or str(row.get("workspace_id") or "") != expected_workspace_id
        or str(row.get("worker_id") or "") != expected_worker_id
    ):
        return HeartbeatEvidence(
            status=HeartbeatStatus.MODE_MISMATCH,
            path="postgres:kdo_engineering_worker_heartbeats",
            mode="engineering-worker",
            max_age_seconds=max_age_seconds,
            reason="durable_heartbeat_scope_mismatch",
        )

    def parse(value: Any) -> datetime | None:
        if isinstance(value, datetime):
            return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            return None

    heartbeat_at = parse(row.get("last_heartbeat_at"))
    runtime_at = parse(row.get("runtime_checked_at"))
    if heartbeat_at is None or runtime_at is None:
        return HeartbeatEvidence(
            status=HeartbeatStatus.INVALID,
            path="postgres:kdo_engineering_worker_heartbeats",
            mode="engineering-worker",
            max_age_seconds=max_age_seconds,
            reason="durable_heartbeat_timestamp_invalid",
        )
    age = (current - heartbeat_at).total_seconds()
    runtime_age = (current - runtime_at).total_seconds()
    runtime_freshness_limit = (
        max_age_seconds
        if runtime_max_age_seconds is None
        else max(0.0, float(runtime_max_age_seconds))
    )
    if age < 0 or runtime_age < 0:
        return HeartbeatEvidence(
            status=HeartbeatStatus.INVALID,
            path="postgres:kdo_engineering_worker_heartbeats",
            mode="engineering-worker",
            max_age_seconds=max_age_seconds,
            reason="durable_heartbeat_from_future",
        )
    if age > max_age_seconds:
        return HeartbeatEvidence(
            status=HeartbeatStatus.STALE,
            path="postgres:kdo_engineering_worker_heartbeats",
            mode="engineering-worker",
            timestamp=heartbeat_at.timestamp(),
            observed_at=heartbeat_at,
            age_seconds=age,
            max_age_seconds=max_age_seconds,
            reason="durable_heartbeat_stale",
        )
    if runtime_age > runtime_freshness_limit:
        return HeartbeatEvidence(
            status=HeartbeatStatus.STALE,
            path="postgres:kdo_engineering_worker_heartbeats",
            mode="engineering-worker",
            timestamp=runtime_at.timestamp(),
            observed_at=runtime_at,
            age_seconds=runtime_age,
            max_age_seconds=max_age_seconds,
            reason="durable_runtime_probe_stale",
        )
    if str(row.get("worker_status") or "") not in {"running", "starting"}:
        return HeartbeatEvidence(
            status=HeartbeatStatus.INVALID,
            path="postgres:kdo_engineering_worker_heartbeats",
            mode="engineering-worker",
            timestamp=heartbeat_at.timestamp(),
            observed_at=heartbeat_at,
            age_seconds=age,
            max_age_seconds=max_age_seconds,
            reason="durable_heartbeat_runtime_not_ready",
            payload=dict(row),
        )
    return HeartbeatEvidence(
        status=HeartbeatStatus.OK,
        path="postgres:kdo_engineering_worker_heartbeats",
        mode="engineering-worker",
        timestamp=heartbeat_at.timestamp(),
        observed_at=heartbeat_at,
        age_seconds=age,
        max_age_seconds=max_age_seconds,
        reason="durable_heartbeat_fresh_runtime_ready",
        payload=dict(row),
    )


def health_evidence_from_row(
    row: Mapping[str, Any] | None,
    *,
    expected_tenant_id: str,
    expected_workspace_id: str,
    expected_worker_id: str,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Build worker health evidence from the same durable heartbeat row.

    A fresh heartbeat proves the process wrote recently. ``runtime_status``
    separately determines whether that running process is healthy.
    """
    if row is None:
        return None
    if (
        str(row.get("tenant_id") or "") != expected_tenant_id
        or str(row.get("workspace_id") or "") != expected_workspace_id
        or str(row.get("worker_id") or "") != expected_worker_id
    ):
        return None
    raw_runtime_check = row.get("runtime_checked_at")
    try:
        runtime_checked_at = (
            raw_runtime_check
            if isinstance(raw_runtime_check, datetime)
            else datetime.fromisoformat(str(raw_runtime_check).replace("Z", "+00:00"))
        )
        if runtime_checked_at.tzinfo is None:
            runtime_checked_at = runtime_checked_at.replace(tzinfo=timezone.utc)
        timestamp = runtime_checked_at.timestamp()
    except (TypeError, ValueError):
        return None
    runtime_status = str(row.get("runtime_status") or "").strip().lower()
    metadata = row.get("runtime_metadata")
    pid = 0
    if isinstance(metadata, Mapping):
        try:
            pid = int(metadata.get("pid") or 0)
        except (TypeError, ValueError):
            pid = 0
    return {
        "schema_version": "kdo.worker_health.v1",
        "worker_id": expected_worker_id,
        "mode": "engineering-worker",
        "status": "ready" if runtime_status == "ready" else "degraded",
        "pid": pid,
        "timestamp": timestamp,
        "observed_at": runtime_checked_at.astimezone(timezone.utc).isoformat(),
        "reason": f"durable_runtime_{runtime_status or 'unknown'}",
    }


def durable_engineering_heartbeat_source(
    environ: Mapping[str, str] | None = None,
    *,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Build a read-only, scope-bound heartbeat source from worker env.

    Returns ``None`` when the worker scope or PostgreSQL URL is absent, so
    readiness reports the Engineering Worker as not running instead of
    trusting a stale local file. This performs no writes.
    """
    import os

    env = os.environ if environ is None else environ
    database_url = (
        env.get("KDO_ENGINEERING_DATABASE_URL")
        or env.get("DATABASE_URL")
        or ""
    ).strip()
    tenant_id = (env.get("KDO_ENGINEERING_TENANT_ID") or "").strip()
    workspace_id = (env.get("KDO_ENGINEERING_WORKSPACE_ID") or "").strip()
    worker_id = (env.get("KDO_ENGINEERING_WORKER_ID") or "").strip()
    if not all((database_url, tenant_id, workspace_id, worker_id)):
        return None
    try:
        import psycopg
    except ImportError:
        return None

    store = PostgresEngineeringWorkerHeartbeatStore(
        lambda: psycopg.connect(database_url, connect_timeout=5)
    )

    def _row() -> Mapping[str, Any] | None:
        try:
            row = store.latest_for_workspace(
                tenant_id=tenant_id, workspace_id=workspace_id
            )
        except EngineeringWorkerHeartbeatError:
            return None
        if row is None:
            return None
        return {**row, "tenant_id": tenant_id, "workspace_id": workspace_id}

    def reader(spec: Any) -> Any:
        return heartbeat_evidence_from_row(
            _row(),
            expected_tenant_id=tenant_id,
            expected_workspace_id=workspace_id,
            expected_worker_id=spec.worker_id,
            max_age_seconds=spec.freshness_threshold_seconds,
            runtime_max_age_seconds=spec.runtime_probe_freshness_threshold_seconds,
            now=now,
        )

    def health(spec: Any) -> dict[str, Any] | None:
        return health_evidence_from_row(
            _row(),
            expected_tenant_id=tenant_id,
            expected_workspace_id=workspace_id,
            expected_worker_id=spec.worker_id,
            now=now,
        )

    return {
        "worker_id": worker_id,
        "heartbeat_reader": reader,
        "worker_health_reader": health,
    }


def engineering_readiness_kwargs(
    environ: Mapping[str, str] | None = None,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Readiness kwargs for API diagnostics. Missing scope yields no reader."""
    source = durable_engineering_heartbeat_source(environ, now=now)
    if source is None:
        return {}
    return {
        "heartbeat_reader": source["heartbeat_reader"],
        "worker_health_reader": source["worker_health_reader"],
    }
