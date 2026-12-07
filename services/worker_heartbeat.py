"""Structured heartbeat evidence for non-HTTP worker processes.

A heartbeat proves only that a process wrote a recent timestamp. It does not
prove that the worker is healthy, that its dependencies are reachable, or that
the heartbeat belongs to the worker being inspected. Callers must validate the
mode, freshness and process identity before treating it as evidence.

The writer is intentionally small and side-effect free apart from the heartbeat
file. It never starts a worker, opens a database connection or calls a provider.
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


DEFAULT_HEARTBEAT_PATH = "/tmp/kdo-runtime-heartbeat.json"
DEFAULT_MAX_AGE_SECONDS = 30.0
_FUTURE_TOLERANCE_SECONDS = 5.0


class HeartbeatStatus(str, Enum):
    OK = "ok"
    MISSING = "missing"
    INVALID = "invalid"
    MODE_MISMATCH = "mode_mismatch"
    STALE = "stale"
    PID_DEAD = "pid_dead"


@dataclass(frozen=True)
class HeartbeatEvidence:
    status: HeartbeatStatus
    path: str
    mode: str | None = None
    pid: int | None = None
    timestamp: float | None = None
    observed_at: datetime | None = None
    age_seconds: float | None = None
    max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS
    reason: str = ""
    pid_alive: bool | None = None
    payload: Mapping[str, Any] = field(default_factory=dict, repr=False)

    @property
    def fresh(self) -> bool:
        return self.status is HeartbeatStatus.OK

    def to_dict(self) -> dict[str, Any]:
        """Return a safe projection. The raw payload is deliberately excluded."""
        return {
            "status": self.status.value,
            "path": self.path,
            "mode": self.mode,
            "pid": self.pid,
            "observed_at": self.observed_at.isoformat() if self.observed_at else None,
            "age_seconds": round(self.age_seconds, 3) if self.age_seconds is not None else None,
            "max_age_seconds": self.max_age_seconds,
            "pid_alive": self.pid_alive,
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


def pid_alive(pid: int) -> bool:
    """Best-effort local process liveness check.

    A missing process returns False. Permission errors mean the process exists
    but cannot be signalled by this user, so they are treated as alive. Unknown
    platforms return True so a probe limitation never fabricates a dead worker.
    """
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, AttributeError):
        return True
    return True


def read_heartbeat(
    path: str | os.PathLike[str] = DEFAULT_HEARTBEAT_PATH,
    *,
    expected_modes: tuple[str, ...] | list[str] | set[str] | None = None,
    max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS,
    now: float | datetime | None = None,
    pid_probe: Callable[[int], bool] | None = None,
) -> HeartbeatEvidence:
    """Read and validate a heartbeat file without mutating it.

    A heartbeat is ``OK`` only when the file is readable, the payload is valid,
    the mode matches (when required), the timestamp is fresh and the recorded
    process is alive. Any other condition is an explicit non-healthy status.
    """
    heartbeat_path = Path(path)
    path_text = str(heartbeat_path)
    try:
        raw = heartbeat_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return HeartbeatEvidence(
            status=HeartbeatStatus.MISSING,
            path=path_text,
            max_age_seconds=max_age_seconds,
            reason="heartbeat_file_missing",
        )
    except OSError as exc:
        return HeartbeatEvidence(
            status=HeartbeatStatus.INVALID,
            path=path_text,
            max_age_seconds=max_age_seconds,
            reason=f"heartbeat_file_unreadable:{type(exc).__name__}",
        )

    try:
        payload = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return HeartbeatEvidence(
            status=HeartbeatStatus.INVALID,
            path=path_text,
            max_age_seconds=max_age_seconds,
            reason="heartbeat_payload_not_json",
        )
    if not isinstance(payload, dict):
        return HeartbeatEvidence(
            status=HeartbeatStatus.INVALID,
            path=path_text,
            max_age_seconds=max_age_seconds,
            reason="heartbeat_payload_not_object",
        )

    try:
        timestamp = float(payload["timestamp"])
        pid = int(payload["pid"])
        mode = str(payload["mode"]).strip()
    except (KeyError, TypeError, ValueError):
        return HeartbeatEvidence(
            status=HeartbeatStatus.INVALID,
            path=path_text,
            max_age_seconds=max_age_seconds,
            reason="heartbeat_payload_missing_fields",
            payload=payload,
        )
    if not mode or pid <= 0 or timestamp <= 0:
        return HeartbeatEvidence(
            status=HeartbeatStatus.INVALID,
            path=path_text,
            mode=mode or None,
            pid=pid if pid > 0 else None,
            max_age_seconds=max_age_seconds,
            reason="heartbeat_payload_invalid_values",
            payload=payload,
        )

    observed_at = datetime.fromtimestamp(timestamp, tz=timezone.utc)
    if expected_modes is not None:
        allowed = {str(item).strip() for item in expected_modes if str(item).strip()}
        if allowed and mode not in allowed:
            return HeartbeatEvidence(
                status=HeartbeatStatus.MODE_MISMATCH,
                path=path_text,
                mode=mode,
                pid=pid,
                timestamp=timestamp,
                observed_at=observed_at,
                max_age_seconds=max_age_seconds,
                reason="heartbeat_mode_mismatch",
                payload=payload,
            )

    current = _coerce_now(now)
    age = current - timestamp
    if age < -_FUTURE_TOLERANCE_SECONDS:
        return HeartbeatEvidence(
            status=HeartbeatStatus.INVALID,
            path=path_text,
            mode=mode,
            pid=pid,
            timestamp=timestamp,
            observed_at=observed_at,
            age_seconds=age,
            max_age_seconds=max_age_seconds,
            reason="heartbeat_timestamp_in_future",
            payload=payload,
        )
    if age > max_age_seconds:
        return HeartbeatEvidence(
            status=HeartbeatStatus.STALE,
            path=path_text,
            mode=mode,
            pid=pid,
            timestamp=timestamp,
            observed_at=observed_at,
            age_seconds=age,
            max_age_seconds=max_age_seconds,
            reason="heartbeat_stale",
            payload=payload,
        )

    alive: bool | None = None
    if pid_probe is not None:
        try:
            alive = bool(pid_probe(pid))
        except Exception:
            alive = None
    if alive is False:
        return HeartbeatEvidence(
            status=HeartbeatStatus.PID_DEAD,
            path=path_text,
            mode=mode,
            pid=pid,
            timestamp=timestamp,
            observed_at=observed_at,
            age_seconds=age,
            max_age_seconds=max_age_seconds,
            pid_alive=False,
            reason="heartbeat_pid_not_alive",
            payload=payload,
        )

    return HeartbeatEvidence(
        status=HeartbeatStatus.OK,
        path=path_text,
        mode=mode,
        pid=pid,
        timestamp=timestamp,
        observed_at=observed_at,
        age_seconds=age,
        max_age_seconds=max_age_seconds,
        pid_alive=alive,
        reason="heartbeat_fresh",
        payload=payload,
    )


def write_heartbeat(
    path: str | os.PathLike[str],
    mode: str,
    *,
    pid: int | None = None,
    timestamp: float | None = None,
) -> Path:
    """Atomically write a heartbeat payload and return its path."""
    heartbeat_mode = str(mode or "").strip()
    if not heartbeat_mode:
        raise ValueError("heartbeat mode is required")
    heartbeat_path = Path(path)
    heartbeat_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "pid": int(pid if pid is not None else os.getpid()),
        "mode": heartbeat_mode,
        "timestamp": float(timestamp if timestamp is not None else time.time()),
    }
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{heartbeat_path.name}.", suffix=".tmp", dir=str(heartbeat_path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
        os.replace(tmp_name, heartbeat_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return heartbeat_path


def clear_heartbeat(path: str | os.PathLike[str]) -> None:
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass


__all__ = [
    "DEFAULT_HEARTBEAT_PATH",
    "DEFAULT_MAX_AGE_SECONDS",
    "HeartbeatEvidence",
    "HeartbeatStatus",
    "clear_heartbeat",
    "pid_alive",
    "read_heartbeat",
    "write_heartbeat",
]
