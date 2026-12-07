"""Bounded, private worker health evidence.

A heartbeat proves only that a process wrote a timestamp. This module adds a
second, separate signal: a worker lifecycle/health snapshot written atomically
by the worker process itself. It is intentionally narrow:

* strict schema and bounded size;
* bound to one ``worker_id`` and one heartbeat ``mode``;
* freshness validated against the same clock used for heartbeat checks;
* written with owner-only permissions on POSIX;
* read-only for the readiness projection.

Self-reported worker health is still not independent certification. A worker
that reports ``running`` is projected as degraded, not healthy, unless it
reports an explicit healthy status. Heartbeat freshness alone never yields
``healthy=True``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import json
import os
from pathlib import Path
import tempfile
import time
from typing import Any, Callable, Mapping

SCHEMA_VERSION = "kdo.worker_health.v1"
ENGINEERING_WORKER_HEALTH_DEFAULT = "/tmp/kdo-engineering-health.json"
ENGINEERING_WORKER_MODE = "engineering-worker"
DEFAULT_MAX_AGE_SECONDS = 30.0
DEFAULT_MAX_BYTES = 4096
_FUTURE_TOLERANCE_SECONDS = 5.0
_ALLOWED_KEYS = frozenset(
    {
        "schema_version",
        "worker_id",
        "mode",
        "pid",
        "timestamp",
        "status",
        "last_job_id",
        "last_error_code",
        "detail",
    }
)
_ALLOWED_STATUSES = frozenset(
    {
        "healthy",
        "ready",
        "ok",
        "running",
        "starting",
        "stopping",
        "degraded",
        "unhealthy",
        "failed",
        "stopped",
        "unavailable",
        "unknown",
    }
)


class HealthEvidenceStatus(str, Enum):
    OK = "ok"
    MISSING = "missing"
    INVALID = "invalid"
    STALE = "stale"
    WORKER_MISMATCH = "worker_mismatch"
    MODE_MISMATCH = "mode_mismatch"
    UNREADABLE = "unreadable"
    OVERSIZED = "oversized"
    PERMISSIONS_TOO_OPEN = "permissions_too_open"


@dataclass(frozen=True)
class HealthEvidence:
    status: HealthEvidenceStatus
    path: str
    worker_id: str | None = None
    mode: str | None = None
    reported_status: str | None = None
    pid: int | None = None
    observed_at: datetime | None = None
    age_seconds: float | None = None
    max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS
    reason: str = ""
    detail: Mapping[str, Any] = field(default_factory=dict, repr=False)

    @property
    def usable(self) -> bool:
        return self.status is HealthEvidenceStatus.OK

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "path": self.path,
            "worker_id": self.worker_id,
            "mode": self.mode,
            "reported_status": self.reported_status,
            "pid": self.pid,
            "observed_at": self.observed_at.isoformat() if self.observed_at else None,
            "age_seconds": round(self.age_seconds, 3) if self.age_seconds is not None else None,
            "max_age_seconds": self.max_age_seconds,
            "reason": self.reason,
        }


def _coerce_now(now: float | datetime | None) -> float:
    if now is None:
        return time.time()
    if isinstance(now, datetime):
        if now.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        return now.timestamp()
    return float(now)


def write_health_evidence(
    path: str | os.PathLike[str],
    *,
    worker_id: str,
    mode: str,
    status: str,
    pid: int | None = None,
    timestamp: float | None = None,
    last_job_id: str | None = None,
    last_error_code: str | None = None,
    detail: Mapping[str, Any] | None = None,
) -> Path:
    """Atomically write bounded, owner-only health evidence."""
    worker = str(worker_id or "").strip()
    heartbeat_mode = str(mode or "").strip()
    reported = str(status or "").strip().lower()
    if not worker or not heartbeat_mode:
        raise ValueError("worker_id and mode are required")
    if reported not in _ALLOWED_STATUSES:
        raise ValueError("unsupported worker health status")

    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "worker_id": worker,
        "mode": heartbeat_mode,
        "pid": int(pid if pid is not None else os.getpid()),
        "timestamp": float(timestamp if timestamp is not None else time.time()),
        "status": reported,
    }
    if last_job_id:
        payload["last_job_id"] = str(last_job_id)[:128]
    if last_error_code:
        payload["last_error_code"] = str(last_error_code)[:128]
    if detail:
        payload["detail"] = {
            str(key)[:64]: value
            for key, value in list(detail.items())[:16]
            if isinstance(value, (str, int, float, bool)) or value is None
        }

    evidence_path = Path(path)
    evidence_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{evidence_path.name}.", suffix=".tmp", dir=str(evidence_path.parent)
    )
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, evidence_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return evidence_path


def _permissions_too_open(path: Path) -> bool:
    if os.name != "posix":
        return False
    try:
        mode = path.stat().st_mode
    except OSError:
        return False
    return bool(mode & 0o077)


def read_health_evidence(
    path: str | os.PathLike[str],
    *,
    expected_worker_id: str,
    expected_modes: tuple[str, ...] | list[str] | set[str] | None = None,
    max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS,
    max_bytes: int = DEFAULT_MAX_BYTES,
    now: float | datetime | None = None,
    pid_probe: Callable[[int], bool] | None = None,
) -> HealthEvidence:
    """Read and validate one private health-evidence file without mutating it."""
    evidence_path = Path(path)
    path_text = str(evidence_path)
    try:
        stat = evidence_path.stat()
    except FileNotFoundError:
        return HealthEvidence(
            status=HealthEvidenceStatus.MISSING,
            path=path_text,
            max_age_seconds=max_age_seconds,
            reason="health_evidence_missing",
        )
    except OSError as exc:
        return HealthEvidence(
            status=HealthEvidenceStatus.UNREADABLE,
            path=path_text,
            max_age_seconds=max_age_seconds,
            reason=f"health_evidence_unreadable:{type(exc).__name__}",
        )
    if stat.st_size > max_bytes:
        return HealthEvidence(
            status=HealthEvidenceStatus.OVERSIZED,
            path=path_text,
            max_age_seconds=max_age_seconds,
            reason="health_evidence_too_large",
        )
    if _permissions_too_open(evidence_path):
        return HealthEvidence(
            status=HealthEvidenceStatus.PERMISSIONS_TOO_OPEN,
            path=path_text,
            max_age_seconds=max_age_seconds,
            reason="health_evidence_permissions_too_open",
        )
    try:
        raw = evidence_path.read_text(encoding="utf-8")
    except OSError as exc:
        return HealthEvidence(
            status=HealthEvidenceStatus.UNREADABLE,
            path=path_text,
            max_age_seconds=max_age_seconds,
            reason=f"health_evidence_unreadable:{type(exc).__name__}",
        )
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return HealthEvidence(
            status=HealthEvidenceStatus.INVALID,
            path=path_text,
            max_age_seconds=max_age_seconds,
            reason="health_evidence_not_json",
        )
    if not isinstance(payload, dict):
        return HealthEvidence(
            status=HealthEvidenceStatus.INVALID,
            path=path_text,
            max_age_seconds=max_age_seconds,
            reason="health_evidence_not_object",
        )
    if set(payload) - _ALLOWED_KEYS:
        return HealthEvidence(
            status=HealthEvidenceStatus.INVALID,
            path=path_text,
            max_age_seconds=max_age_seconds,
            reason="health_evidence_unknown_fields",
        )
    if payload.get("schema_version") != SCHEMA_VERSION:
        return HealthEvidence(
            status=HealthEvidenceStatus.INVALID,
            path=path_text,
            max_age_seconds=max_age_seconds,
            reason="health_evidence_schema_mismatch",
        )
    try:
        worker_id = str(payload["worker_id"]).strip()
        mode = str(payload["mode"]).strip()
        pid = int(payload["pid"])
        timestamp = float(payload["timestamp"])
        reported = str(payload["status"]).strip().lower()
    except (KeyError, TypeError, ValueError):
        return HealthEvidence(
            status=HealthEvidenceStatus.INVALID,
            path=path_text,
            max_age_seconds=max_age_seconds,
            reason="health_evidence_missing_fields",
        )
    if not worker_id or not mode or pid <= 0 or timestamp <= 0 or reported not in _ALLOWED_STATUSES:
        return HealthEvidence(
            status=HealthEvidenceStatus.INVALID,
            path=path_text,
            worker_id=worker_id or None,
            mode=mode or None,
            max_age_seconds=max_age_seconds,
            reason="health_evidence_invalid_values",
        )
    if worker_id != str(expected_worker_id or "").strip():
        return HealthEvidence(
            status=HealthEvidenceStatus.WORKER_MISMATCH,
            path=path_text,
            worker_id=worker_id,
            mode=mode,
            reported_status=reported,
            max_age_seconds=max_age_seconds,
            reason="health_evidence_worker_mismatch",
        )
    if expected_modes is not None:
        allowed = {str(item).strip() for item in expected_modes if str(item).strip()}
        if allowed and mode not in allowed:
            return HealthEvidence(
                status=HealthEvidenceStatus.MODE_MISMATCH,
                path=path_text,
                worker_id=worker_id,
                mode=mode,
                reported_status=reported,
                max_age_seconds=max_age_seconds,
                reason="health_evidence_mode_mismatch",
            )

    observed_at = datetime.fromtimestamp(timestamp, tz=timezone.utc)
    age = _coerce_now(now) - timestamp
    if age < -_FUTURE_TOLERANCE_SECONDS:
        return HealthEvidence(
            status=HealthEvidenceStatus.INVALID,
            path=path_text,
            worker_id=worker_id,
            mode=mode,
            reported_status=reported,
            observed_at=observed_at,
            age_seconds=age,
            max_age_seconds=max_age_seconds,
            reason="health_evidence_timestamp_in_future",
        )
    if age > max_age_seconds:
        return HealthEvidence(
            status=HealthEvidenceStatus.STALE,
            path=path_text,
            worker_id=worker_id,
            mode=mode,
            reported_status=reported,
            observed_at=observed_at,
            age_seconds=age,
            max_age_seconds=max_age_seconds,
            reason="health_evidence_stale",
        )

    alive: bool | None = None
    if pid_probe is not None:
        try:
            alive = bool(pid_probe(pid))
        except Exception:
            alive = None
    if alive is False:
        return HealthEvidence(
            status=HealthEvidenceStatus.INVALID,
            path=path_text,
            worker_id=worker_id,
            mode=mode,
            reported_status=reported,
            pid=pid,
            observed_at=observed_at,
            age_seconds=age,
            max_age_seconds=max_age_seconds,
            reason="health_evidence_pid_not_alive",
        )

    return HealthEvidence(
        status=HealthEvidenceStatus.OK,
        path=path_text,
        worker_id=worker_id,
        mode=mode,
        reported_status=reported,
        pid=pid,
        observed_at=observed_at,
        age_seconds=age,
        max_age_seconds=max_age_seconds,
        reason="health_evidence_fresh",
        detail={
            key: payload[key]
            for key in ("last_job_id", "last_error_code", "detail")
            if key in payload
        },
    )


def engineering_health_evidence_path(environ: Mapping[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    return env.get(
        "KDO_ENGINEERING_HEALTH_EVIDENCE_FILE",
        ENGINEERING_WORKER_HEALTH_DEFAULT,
    )


def publish_engineering_health(
    snapshot: Mapping[str, Any],
    *,
    path: str | os.PathLike[str] | None = None,
    environ: Mapping[str, str] | None = None,
    timestamp: float | None = None,
) -> Path | None:
    """Persist one bounded engineering-worker health snapshot.

    Returns ``None`` when the snapshot has no usable worker identity. A health
    callback must never crash the worker, so callers should still guard I/O.
    """
    worker_id = str(snapshot.get("worker_id") or "").strip()
    if not worker_id:
        return None
    status = str(snapshot.get("status") or "unknown").strip().lower()
    return write_health_evidence(
        path or engineering_health_evidence_path(environ),
        worker_id=worker_id,
        mode=ENGINEERING_WORKER_MODE,
        status=status,
        timestamp=timestamp,
        last_job_id=str(snapshot.get("last_job_id") or "") or None,
        last_error_code=str(snapshot.get("last_error_code") or "") or None,
        detail={
            "started_at": snapshot.get("started_at"),
            "last_job_result_at": snapshot.get("last_job_result_at"),
            "stopped_at": snapshot.get("stopped_at"),
        },
    )


def clear_health_evidence(path: str | os.PathLike[str]) -> None:
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass


__all__ = [
    "DEFAULT_MAX_AGE_SECONDS",
    "ENGINEERING_WORKER_HEALTH_DEFAULT",
    "ENGINEERING_WORKER_MODE",
    "DEFAULT_MAX_BYTES",
    "HealthEvidence",
    "HealthEvidenceStatus",
    "SCHEMA_VERSION",
    "clear_health_evidence",
    "engineering_health_evidence_path",
    "publish_engineering_health",
    "read_health_evidence",
    "write_health_evidence",
]
