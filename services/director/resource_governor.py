"""Workspace resource budgets, concurrency and rate limits.

The governor reserves bounded resources before a dispatch and releases them
when a task ends. It never executes work, retries automatically, or grants
authority. Budgets, rate windows and reservations are persisted in a
transactional ledger so they survive process restarts and cannot be bypassed
with process-local state.
"""
from __future__ import annotations

import math
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol


class ResourceGovernorError(ValueError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ResourceGovernorError("resource_time_must_be_timezone_aware")
    return value.astimezone(timezone.utc)


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ResourceGovernorError(f"{name}_must_be_number")
    if value < 0:
        raise ResourceGovernorError(f"{name}_must_be_non_negative")
    return float(value)


@dataclass(frozen=True)
class ResourceLimits:
    workspace_id: str
    max_tokens: int = 200_000
    max_provider_calls: int = 500
    max_cost_usd: float = 10.0
    max_concurrent_tasks: int = 4
    window_seconds: int = 3600
    max_requests_per_minute: int = 60

    def __post_init__(self) -> None:
        if not str(self.workspace_id or "").strip():
            raise ResourceGovernorError("resource_workspace_id_required")
        for name in (
            "max_tokens",
            "max_provider_calls",
            "max_concurrent_tasks",
            "window_seconds",
            "max_requests_per_minute",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ResourceGovernorError(f"{name}_must_be_positive_integer")
        if _number(self.max_cost_usd, "max_cost_usd") <= 0:
            raise ResourceGovernorError("max_cost_usd_must_be_positive")


@dataclass(frozen=True)
class ResourceRequest:
    request_id: str
    workspace_id: str
    mission_id: str
    task_id: str = ""
    tokens: int = 0
    provider_calls: int = 0
    cost_usd: float = 0.0
    concurrency: int = 1

    def __post_init__(self) -> None:
        for name in ("request_id", "workspace_id", "mission_id"):
            if not str(getattr(self, name) or "").strip():
                raise ResourceGovernorError(f"resource_{name}_required")
        for name in ("tokens", "provider_calls", "concurrency"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ResourceGovernorError(f"resource_{name}_invalid")
        _number(self.cost_usd, "resource_cost_usd")


@dataclass(frozen=True)
class ResourceDecision:
    allowed: bool
    reason: str
    request_id: str
    remaining_tokens: int = 0
    remaining_provider_calls: int = 0
    remaining_cost_usd: float = 0.0
    remaining_concurrency: int = 0
    retry_after_seconds: int = 0
    execution_authority_granted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "request_id": self.request_id,
            "remaining_tokens": self.remaining_tokens,
            "remaining_provider_calls": self.remaining_provider_calls,
            "remaining_cost_usd": round(self.remaining_cost_usd, 6),
            "remaining_concurrency": self.remaining_concurrency,
            "retry_after_seconds": self.retry_after_seconds,
            "execution_authority_granted": False,
        }


@dataclass(frozen=True)
class ResourceReservation:
    request_id: str
    workspace_id: str
    mission_id: str
    task_id: str
    tokens: int
    provider_calls: int
    cost_usd: float
    concurrency: int
    reserved_at: datetime
    expires_at: datetime
    released_at: datetime | None = None

    def active(self, now: datetime) -> bool:
        return self.released_at is None and now < self.expires_at


class ResourceLedger(Protocol):
    durable: bool

    def configure(
        self, limits: ResourceLimits, *, now: datetime | None = None
    ) -> None: ...

    def reserve(
        self,
        request: ResourceRequest,
        *,
        now: datetime,
        reservation_ttl_seconds: int,
    ) -> ResourceDecision: ...

    def release(self, request_id: str, *, now: datetime) -> ResourceReservation: ...

    def reservation(self, request_id: str) -> ResourceReservation | None: ...


class SqliteResourceLedger:
    """Transactional resource ledger backed by SQLite.

    A file-backed database survives restarts and serialises concurrent
    reservations with ``BEGIN IMMEDIATE``. ``:memory:`` is available for tests
    and is explicitly reported as non-durable.
    """

    def __init__(self, db_path: str = ":memory:") -> None:
        self.db_path = db_path or ":memory:"
        self.durable = self.db_path not in {":memory:", ""}
        self._lock = threading.Lock()
        self._db = sqlite3.connect(
            self.db_path, check_same_thread=False, isolation_level=None
        )
        self._db.row_factory = sqlite3.Row
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS resource_limits (
                workspace_id TEXT PRIMARY KEY,
                max_tokens INTEGER NOT NULL,
                max_provider_calls INTEGER NOT NULL,
                max_cost_usd REAL NOT NULL,
                max_concurrent_tasks INTEGER NOT NULL,
                window_seconds INTEGER NOT NULL,
                max_requests_per_minute INTEGER NOT NULL,
                configured_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS resource_budget_windows (
                workspace_id TEXT PRIMARY KEY,
                window_started_at TEXT NOT NULL,
                tokens INTEGER NOT NULL DEFAULT 0,
                provider_calls INTEGER NOT NULL DEFAULT 0,
                cost_usd REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS resource_rate_windows (
                workspace_id TEXT PRIMARY KEY,
                window_started_at TEXT NOT NULL,
                requests INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS resource_reservations (
                request_id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL,
                mission_id TEXT NOT NULL,
                task_id TEXT NOT NULL DEFAULT '',
                tokens INTEGER NOT NULL,
                provider_calls INTEGER NOT NULL,
                cost_usd REAL NOT NULL,
                concurrency INTEGER NOT NULL,
                reserved_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                released_at TEXT
            );
            CREATE INDEX IF NOT EXISTS resource_reservations_active
                ON resource_reservations (workspace_id, released_at, expires_at);
            """
        )

    def close(self) -> None:
        self._db.close()

    def configure(
        self, limits: ResourceLimits, *, now: datetime | None = None
    ) -> None:
        current = _utc(now or _now()).isoformat()
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute(
                    """
                    INSERT INTO resource_limits (
                        workspace_id, max_tokens, max_provider_calls, max_cost_usd,
                        max_concurrent_tasks, window_seconds, max_requests_per_minute,
                        configured_at
                    ) VALUES (?,?,?,?,?,?,?,?)
                    ON CONFLICT(workspace_id) DO UPDATE SET
                        max_tokens=excluded.max_tokens,
                        max_provider_calls=excluded.max_provider_calls,
                        max_cost_usd=excluded.max_cost_usd,
                        max_concurrent_tasks=excluded.max_concurrent_tasks,
                        window_seconds=excluded.window_seconds,
                        max_requests_per_minute=excluded.max_requests_per_minute,
                        configured_at=excluded.configured_at
                    """,
                    (
                        limits.workspace_id,
                        limits.max_tokens,
                        limits.max_provider_calls,
                        limits.max_cost_usd,
                        limits.max_concurrent_tasks,
                        limits.window_seconds,
                        limits.max_requests_per_minute,
                        current,
                    ),
                )
                self._db.execute(
                    "INSERT OR IGNORE INTO resource_budget_windows "
                    "(workspace_id, window_started_at) VALUES (?,?)",
                    (limits.workspace_id, current),
                )
                self._db.execute(
                    "INSERT OR IGNORE INTO resource_rate_windows "
                    "(workspace_id, window_started_at) VALUES (?,?)",
                    (limits.workspace_id, current),
                )
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def _limits(self, workspace_id: str) -> ResourceLimits:
        row = self._db.execute(
            "SELECT * FROM resource_limits WHERE workspace_id=?", (workspace_id,)
        ).fetchone()
        if row is None:
            raise ResourceGovernorError("resource_workspace_not_configured")
        return ResourceLimits(
            workspace_id=row["workspace_id"],
            max_tokens=row["max_tokens"],
            max_provider_calls=row["max_provider_calls"],
            max_cost_usd=row["max_cost_usd"],
            max_concurrent_tasks=row["max_concurrent_tasks"],
            window_seconds=row["window_seconds"],
            max_requests_per_minute=row["max_requests_per_minute"],
        )

    @staticmethod
    def _roll_window(
        started_at: datetime, now: datetime, seconds: int
    ) -> tuple[datetime, bool]:
        if now < started_at or now - started_at >= timedelta(seconds=seconds):
            return now, True
        return started_at, False

    def _active_concurrency(self, workspace_id: str, now: datetime) -> int:
        row = self._db.execute(
            """
            SELECT COALESCE(SUM(concurrency), 0) AS total
              FROM resource_reservations
             WHERE workspace_id=?
               AND released_at IS NULL
               AND expires_at > ?
            """,
            (workspace_id, now.isoformat()),
        ).fetchone()
        return int(row["total"] or 0)

    def reserve(
        self,
        request: ResourceRequest,
        *,
        now: datetime,
        reservation_ttl_seconds: int = 300,
    ) -> ResourceDecision:
        current = _utc(now)
        if (
            isinstance(reservation_ttl_seconds, bool)
            or not isinstance(reservation_ttl_seconds, int)
            or not 1 <= reservation_ttl_seconds <= 3600
        ):
            raise ResourceGovernorError("resource_reservation_ttl_invalid")
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                limits = self._limits(request.workspace_id)
                budget = self._db.execute(
                    "SELECT * FROM resource_budget_windows WHERE workspace_id=?",
                    (request.workspace_id,),
                ).fetchone()
                rate = self._db.execute(
                    "SELECT * FROM resource_rate_windows WHERE workspace_id=?",
                    (request.workspace_id,),
                ).fetchone()
                previous_budget_start = datetime.fromisoformat(
                    budget["window_started_at"]
                )
                previous_rate_start = datetime.fromisoformat(rate["window_started_at"])
                budget_started, budget_rolled = self._roll_window(
                    previous_budget_start, current, limits.window_seconds
                )
                rate_started, rate_rolled = self._roll_window(
                    previous_rate_start, current, 60
                )
                tokens = 0 if budget_rolled else int(budget["tokens"])
                provider_calls = 0 if budget_rolled else int(budget["provider_calls"])
                cost_usd = 0.0 if budget_rolled else float(budget["cost_usd"])
                requests = 0 if rate_rolled else int(rate["requests"])
                concurrent = self._active_concurrency(request.workspace_id, current)

                def remaining() -> tuple[int, int, float, int, int]:
                    elapsed = max(0.0, (current - rate_started).total_seconds())
                    return (
                        max(0, limits.max_tokens - tokens),
                        max(0, limits.max_provider_calls - provider_calls),
                        max(0.0, limits.max_cost_usd - cost_usd),
                        max(0, limits.max_concurrent_tasks - concurrent),
                        max(1, int(math.ceil(60 - elapsed))),
                    )

                def deny(reason: str, *, retry_after: int = 0) -> ResourceDecision:
                    r = remaining()
                    self._db.execute("ROLLBACK")
                    return ResourceDecision(
                        False,
                        reason,
                        request.request_id,
                        remaining_tokens=r[0],
                        remaining_provider_calls=r[1],
                        remaining_cost_usd=r[2],
                        remaining_concurrency=r[3],
                        retry_after_seconds=retry_after,
                    )

                if requests >= limits.max_requests_per_minute:
                    return deny("resource_rate_limited", retry_after=remaining()[4])
                if tokens + request.tokens > limits.max_tokens:
                    return deny("resource_token_budget_exceeded")
                if provider_calls + request.provider_calls > limits.max_provider_calls:
                    return deny("resource_provider_budget_exceeded")
                if cost_usd + request.cost_usd > limits.max_cost_usd + 1e-9:
                    return deny("resource_cost_budget_exceeded")
                if concurrent + request.concurrency > limits.max_concurrent_tasks:
                    return deny("resource_concurrency_exceeded")

                expires_at = current + timedelta(seconds=reservation_ttl_seconds)
                self._db.execute(
                    """
                    INSERT INTO resource_reservations (
                        request_id, workspace_id, mission_id, task_id, tokens,
                        provider_calls, cost_usd, concurrency, reserved_at,
                        expires_at, released_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,NULL)
                    """,
                    (
                        request.request_id,
                        request.workspace_id,
                        request.mission_id,
                        request.task_id,
                        request.tokens,
                        request.provider_calls,
                        float(request.cost_usd),
                        request.concurrency,
                        current.isoformat(),
                        expires_at.isoformat(),
                    ),
                )
                self._db.execute(
                    """
                    INSERT INTO resource_budget_windows (
                        workspace_id, window_started_at, tokens, provider_calls, cost_usd
                    ) VALUES (?,?,?,?,?)
                    ON CONFLICT(workspace_id) DO UPDATE SET
                        window_started_at=excluded.window_started_at,
                        tokens=excluded.tokens,
                        provider_calls=excluded.provider_calls,
                        cost_usd=excluded.cost_usd
                    """,
                    (
                        request.workspace_id,
                        budget_started.isoformat(),
                        tokens + request.tokens,
                        provider_calls + request.provider_calls,
                        cost_usd + float(request.cost_usd),
                    ),
                )
                self._db.execute(
                    """
                    INSERT INTO resource_rate_windows (
                        workspace_id, window_started_at, requests
                    ) VALUES (?,?,?)
                    ON CONFLICT(workspace_id) DO UPDATE SET
                        window_started_at=excluded.window_started_at,
                        requests=excluded.requests
                    """,
                    (request.workspace_id, rate_started.isoformat(), requests + 1),
                )
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
        return ResourceDecision(
            True,
            "resource_reserved",
            request.request_id,
            remaining_tokens=limits.max_tokens - (tokens + request.tokens),
            remaining_provider_calls=limits.max_provider_calls
            - (provider_calls + request.provider_calls),
            remaining_cost_usd=limits.max_cost_usd
            - (cost_usd + float(request.cost_usd)),
            remaining_concurrency=limits.max_concurrent_tasks
            - (concurrent + request.concurrency),
        )

    def release(self, request_id: str, *, now: datetime) -> ResourceReservation:
        current = _utc(now)
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                row = self._db.execute(
                    "SELECT * FROM resource_reservations WHERE request_id=?",
                    (str(request_id or "").strip(),),
                ).fetchone()
                if row is None:
                    self._db.execute("ROLLBACK")
                    raise ResourceGovernorError("resource_reservation_not_found")
                if row["released_at"] is not None:
                    self._db.execute("ROLLBACK")
                    raise ResourceGovernorError("resource_reservation_released")
                self._db.execute(
                    "UPDATE resource_reservations SET released_at=? WHERE request_id=?",
                    (current.isoformat(), row["request_id"]),
                )
                self._db.execute("COMMIT")
            except ResourceGovernorError:
                raise
            except Exception:
                self._db.execute("ROLLBACK")
                raise
        return ResourceReservation(
            request_id=row["request_id"],
            workspace_id=row["workspace_id"],
            mission_id=row["mission_id"],
            task_id=row["task_id"],
            tokens=row["tokens"],
            provider_calls=row["provider_calls"],
            cost_usd=float(row["cost_usd"]),
            concurrency=row["concurrency"],
            reserved_at=datetime.fromisoformat(row["reserved_at"]),
            expires_at=datetime.fromisoformat(row["expires_at"]),
            released_at=current,
        )

    def reservation(self, request_id: str) -> ResourceReservation | None:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM resource_reservations WHERE request_id=?",
                (str(request_id or "").strip(),),
            ).fetchone()
        if row is None:
            return None
        return ResourceReservation(
            request_id=row["request_id"],
            workspace_id=row["workspace_id"],
            mission_id=row["mission_id"],
            task_id=row["task_id"],
            tokens=row["tokens"],
            provider_calls=row["provider_calls"],
            cost_usd=float(row["cost_usd"]),
            concurrency=row["concurrency"],
            reserved_at=datetime.fromisoformat(row["reserved_at"]),
            expires_at=datetime.fromisoformat(row["expires_at"]),
            released_at=datetime.fromisoformat(row["released_at"])
            if row["released_at"]
            else None,
        )


class ResourceGovernor:
    def __init__(
        self,
        ledger: ResourceLedger | None = None,
        *,
        require_durable: bool = False,
    ) -> None:
        self.ledger = ledger or SqliteResourceLedger(":memory:")
        self.durable = bool(getattr(self.ledger, "durable", False))
        if require_durable and not self.durable:
            raise ResourceGovernorError("resource_ledger_not_durable")

    def configure(
        self, limits: ResourceLimits, *, now: datetime | None = None
    ) -> None:
        self.ledger.configure(limits, now=now)

    def reserve(
        self,
        request: ResourceRequest,
        *,
        now: datetime | None = None,
        reservation_ttl_seconds: int = 300,
    ) -> ResourceDecision:
        return self.ledger.reserve(
            request,
            now=_utc(now or _now()),
            reservation_ttl_seconds=reservation_ttl_seconds,
        )

    def release(
        self, request_id: str, *, now: datetime | None = None
    ) -> ResourceReservation:
        return self.ledger.release(
            str(request_id or "").strip(), now=_utc(now or _now())
        )

    def reservation(self, request_id: str) -> ResourceReservation | None:
        return self.ledger.reservation(request_id)


__all__ = [
    "ResourceDecision",
    "ResourceGovernor",
    "ResourceGovernorError",
    "ResourceLedger",
    "ResourceLimits",
    "ResourceRequest",
    "ResourceReservation",
    "SqliteResourceLedger",
]
