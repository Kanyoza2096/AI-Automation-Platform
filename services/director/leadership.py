"""Single-active-owner lease for the Director background loops.

The Director runs two long-lived loops (``_main_loop`` and
``_event_drain_loop``). Without coordination every replica of the service
would run both loops, duplicating observations, detector runs, mission
execution and event publication. This module gates those loops behind a
Redis-backed lease so that exactly one replica is the active owner.

The implementation reuses the existing ``core.distributed_lock.DistributedLock``
(no new service or dependency) and is deliberately strict:

* ``require_distributed=True`` - a process-local thread lock is never treated
  as ownership, because another process cannot observe it.
* Renewal - the lock heartbeat extends the TTL while this process is alive.
* Bounded fail-closed - once this instance has been the owner, losing the lease
  (expiry, renewal failure, Redis outage) makes it step down immediately and
  stop processing. It never keeps acting as a stale owner.
* When Redis is unavailable at acquisition time the instance stays a
  non-owner and retries on a bounded cadence; it does not process.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Optional

from core.distributed_lock import DistributedLock, LockMode

log = logging.getLogger("kanyoza.director.leadership")

DEFAULT_LEASE_SECONDS = 90
DEFAULT_RENEW_INTERVAL_SECONDS = 30
DEFAULT_ACQUIRE_RETRY_SECONDS = 15


class DirectorLeadership:
    """Owns the Director's cross-process processing lease.

    ``ensure_leadership`` is the single entry point the loops call before doing
    any work. It returns ``True`` only while this instance owns a valid
    distributed lease (or leadership is disabled because no coordination
    backend is configured).
    """

    def __init__(
        self,
        redis_client: Any = None,
        *,
        name: str = "director:loops",
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
        renew_interval_seconds: float = DEFAULT_RENEW_INTERVAL_SECONDS,
        acquire_retry_seconds: float = DEFAULT_ACQUIRE_RETRY_SECONDS,
        lock_factory: Any = None,
    ) -> None:
        self.name = name
        self.enabled = redis_client is not None
        self._is_leader = False
        self._acquire_retry_seconds = max(0.0, float(acquire_retry_seconds))
        self._last_acquire_attempt_monotonic = 0.0
        factory = lock_factory or DistributedLock
        self._lock = factory(
            name=name,
            redis_client=redis_client,
            timeout_seconds=lease_seconds,
            allow_local_fallback=False,
            auto_renew=True,
            renew_interval_seconds=renew_interval_seconds,
        )
        if not self.enabled:
            # With no coordination backend the process runs as the sole owner,
            # matching the pre-existing single-instance behaviour.
            self._is_leader = True

    @property
    def is_leader(self) -> bool:
        return self._is_leader

    def ensure_leadership(self) -> bool:
        """Return True if this instance may process right now."""
        if not self.enabled:
            return True
        if self._is_leader:
            if self._lock.is_lease_valid:
                return True
            self._step_down("lease_lost")
            return False
        return self._try_acquire()

    def _try_acquire(self) -> bool:
        now = time.monotonic()
        if now - self._last_acquire_attempt_monotonic < self._acquire_retry_seconds:
            return False
        self._last_acquire_attempt_monotonic = now
        try:
            acquired = self._lock.acquire(require_distributed=True)
        except Exception:  # noqa: BLE001 - acquisition must fail closed
            acquired = False
        if acquired and self._lock.mode == LockMode.DISTRIBUTED:
            self._is_leader = True
            log.info(
                "Director leadership acquired (name=%s lease_seconds=%s)",
                self.name,
                int(self._lock.timeout_seconds),
            )
            return True
        if acquired:
            # Defensive: never accept a non-distributed ownership claim.
            try:
                self._lock.release()
            except Exception:  # noqa: BLE001
                pass
        self._is_leader = False
        if self._lock.mode == LockMode.UNAVAILABLE:
            log.warning(
                "Director leadership unavailable; loops fail closed until a "
                "coordination backend is reachable (name=%s)",
                self.name,
            )
        return False

    def _step_down(self, reason: str) -> None:
        if self._is_leader:
            log.error(
                "Director leadership lost (%s); background loops fail closed "
                "and stop processing (name=%s)",
                reason,
                self.name,
            )
        self._is_leader = False
        try:
            self._lock.release()
        except Exception:  # noqa: BLE001 - release must not raise on shutdown
            pass

    def release(self) -> None:
        """Release the lease and stop acting as the owner (shutdown path)."""
        self._step_down("release")
        self._last_acquire_attempt_monotonic = 0.0

    def describe(self) -> dict:
        return {
            "enabled": self.enabled,
            "is_leader": self._is_leader,
            "mode": self._lock.mode.value if self.enabled else "disabled",
            "lease_seconds": int(self._lock.timeout_seconds) if self.enabled else 0,
            "lease_valid": bool(self._lock.is_lease_valid) if self.enabled else False,
        }
