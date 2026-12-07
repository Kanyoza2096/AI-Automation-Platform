from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from services.kdo_engineering_console_provider import PostgresEngineeringConsoleProvider
from services.kdo_engineering_worker_heartbeat import PostgresEngineeringWorkerHeartbeatStore


class _Cursor:
    def __init__(self, *, row=None, columns=()):
        self.row = row
        self.description = [(name,) for name in columns]
        self.calls = []
        self.closed = False

    def execute(self, sql, params=None):
        self.calls.append((sql, params))

    def fetchone(self):
        return self.row

    def close(self):
        self.closed = True


class _Connection:
    def __init__(self, cursor):
        self._cursor = cursor
        self.committed = False
        self.rolled_back = False
        self.closed = False

    def cursor(self):
        return self._cursor

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


def test_worker_heartbeat_store_persists_allowlisted_runtime_metadata_only():
    cursor = _Cursor()
    connection = _Connection(cursor)
    store = PostgresEngineeringWorkerHeartbeatStore(lambda: connection)
    now = datetime.now(timezone.utc)

    store.record(
        tenant_id="workspace-a",
        workspace_id="workspace-a",
        worker_id="worker-a",
        worker_status="running",
        runtime_provider="daytona",
        runtime_status="ready",
        execution_mode="remote",
        runtime_checked_at=now,
        started_at=now,
        stopped_at=None,
        last_job_id="job-a",
        last_job_result_at=now,
        runtime_metadata={
            "image_ref": "registry.example/worker@sha256:" + "a" * 64,
            "sdk_version": "2.8.0",
            "runtime_region": "eu",
            "api_key": "must-never-be-persisted",
            "database_url": "must-never-be-persisted",
        },
    )

    sql, params = cursor.calls[0]
    metadata = json.loads(params[-1])
    assert "ON CONFLICT" in sql
    assert "last_heartbeat_at=NOW()" in sql
    assert connection.committed is True
    assert connection.closed is True
    assert metadata == {
        "image_ref": "registry.example/worker@sha256:" + "a" * 64,
        "sdk_version": "2.8.0",
        "runtime_region": "eu",
    }
    assert "must-never-be-persisted" not in params[-1]


def test_console_reports_sandbox_execution_only_with_fresh_running_daytona_heartbeat():
    now = datetime.now(timezone.utc)
    columns = (
        "worker_id", "worker_status", "runtime_provider", "runtime_status",
        "execution_mode", "runtime_checked_at", "last_heartbeat_at",
        "started_at", "stopped_at", "last_job_id", "last_job_result_at",
        "last_error_code", "runtime_metadata",
    )
    row = (
        "worker-a", "running", "daytona", "ready", "remote",
        now - timedelta(seconds=5), now - timedelta(seconds=2),
        now - timedelta(minutes=2), None, None, None, None,
        {"image_ref": "registry.example/worker@sha256:" + "a" * 64, "sdk_version": "2.8.0"},
    )
    db_cursor = _Cursor(row=(1,))
    heartbeat_cursor = _Cursor(row=row, columns=columns)
    connections = iter((_Connection(db_cursor), _Connection(heartbeat_cursor)))
    provider = PostgresEngineeringConsoleProvider(
        lambda: next(connections),
        plan_generator=lambda **_: {"steps": ["test"]},
    )

    result = provider.capabilities(workspace_id="workspace-a")

    assert result["database_connected"] is True
    assert result["runtime_connected"] is True
    assert result["worker_process_connected"] is True
    assert result["dynamic_agent_planning"] is True
    assert result["sandbox_execution"] is True
    assert result["sandbox_worker_alive"] is True
    assert result["sandbox_worker_status"] == "running"
    assert result["sandbox_runtime_provider"] == "daytona"
    assert result["sandbox_runtime_status"] == "ready"
    assert result["sandbox_sdk_version"] == "2.8.0"


def test_console_keeps_sandbox_execution_disabled_for_stale_or_unverified_runtime():
    now = datetime.now(timezone.utc)
    columns = (
        "worker_id", "worker_status", "runtime_provider", "runtime_status",
        "execution_mode", "runtime_checked_at", "last_heartbeat_at",
        "started_at", "stopped_at", "last_job_id", "last_job_result_at",
        "last_error_code", "runtime_metadata",
    )
    row = (
        "worker-a", "running", "daytona", "ready", "remote",
        now - timedelta(minutes=4), now - timedelta(minutes=4),
        now - timedelta(minutes=6), None, None, None, None, {},
    )
    db_cursor = _Cursor(row=(1,))
    heartbeat_cursor = _Cursor(row=row, columns=columns)
    connections = iter((_Connection(db_cursor), _Connection(heartbeat_cursor)))
    provider = PostgresEngineeringConsoleProvider(lambda: next(connections))

    result = provider.capabilities(workspace_id="workspace-a")

    assert result["sandbox_execution"] is False
    assert result["runtime_connected"] is False
    assert result["worker_process_connected"] is False
    assert result["sandbox_worker_alive"] is False
