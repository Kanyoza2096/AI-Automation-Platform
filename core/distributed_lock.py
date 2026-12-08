"""
Distributed coordination lock — honest modes (architecture report §21).

Redis / DB distributed coordination
        │
        ▼
persistent ownership

If Redis is unavailable:
  mode = DEGRADED_LOCAL
  → single-process only; callers that require multi-instance safety
    must refuse autonomous publish / critical jobs.

Never pretend an in-process lock is a distributed lock.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
import uuid
from enum import Enum
from typing import Any, Optional

logger = logging.getLogger("kanyoza.core.distributed_lock")


class LockMode(str, Enum):
    DISTRIBUTED = "distributed"       # Redis held
    DEGRADED_LOCAL = "degraded_local" # process-local only
    CONTENDED = "contended"           # Redis is healthy; another owner holds the key
    UNAVAILABLE = "unavailable"       # Redis unavailable or coordination failed


class DistributedLock:
    """
    Acquire semantics:
      - Prefer Redis SET NX EX
      - If Redis missing/fails: fall back to thread lock and mark DEGRADED_LOCAL
      - acquire() returns True/False; check .mode after acquire
      - require_distributed=True → do not fall back (return False, mode=UNAVAILABLE)
    """

    def __init__(
        self,
        name: str,
        redis_client: Any = None,
        timeout_seconds: float = 300.0,
        *,
        allow_local_fallback: bool = True,
        auto_renew: bool = False,
        renew_interval_seconds: Optional[float] = None,
    ):
        self.name = name
        self.redis = redis_client
        self.timeout_seconds = timeout_seconds
        self.allow_local_fallback = allow_local_fallback
        self._thread_lock = threading.Lock()
        self._lock_holder: Optional[str] = None
        self._lock_fingerprint: Optional[str] = None
        self._lock_expires: float = 0.0
        self.mode: LockMode = LockMode.UNAVAILABLE
        self._redis_healthy: Optional[bool] = None
        self.auto_renew = bool(auto_renew)
        self.renew_interval_seconds = (
            max(0.01, float(renew_interval_seconds))
            if renew_interval_seconds is not None
            else max(1.0, min(30.0, self.timeout_seconds / 3.0))
        )
        self._heartbeat_stop = threading.Event()
        self._heartbeat_thread: Optional[threading.Thread] = None
        self._lease_lost = False

    @property
    def is_distributed(self) -> bool:
        return self.mode == LockMode.DISTRIBUTED

    @property
    def is_degraded_local(self) -> bool:
        return self.mode == LockMode.DEGRADED_LOCAL

    def acquire(self, *, require_distributed: bool = False) -> bool:
        """
        Try to acquire. Sets self.mode.

        require_distributed=True: only succeed with Redis; no local fallback.
        """
        # Redis path. The client must be genuinely reachable; its convenience
        # fallback must never be mistaken for distributed ownership.
        if self.redis is not None:
            try:
                if hasattr(self.redis, "is_available") and not self.redis.is_available:
                    raise RuntimeError("Redis client is unavailable")
                token = uuid.uuid4().hex
                # Coordination must bypass RedisClient's normal in-memory fallback.
                set_operation = getattr(self.redis, "set_distributed", None)
                if not callable(set_operation):
                    set_operation = getattr(self.redis, "set")
                result = set_operation(
                    f"lock:{self.name}",
                    token,
                    ex=int(self.timeout_seconds),
                    nx=True,
                )
                if result:
                    self._lock_holder = token
                    self._lock_fingerprint = hashlib.sha1(token.encode("utf-8")).hexdigest()[:12]
                    self._lock_expires = time.monotonic() + self.timeout_seconds
                    self.mode = LockMode.DISTRIBUTED
                    self._redis_healthy = True
                    self._lease_lost = False
                    self._heartbeat_stop.clear()
                    if self.auto_renew:
                        self._start_heartbeat()
                    logger.info(
                        "DistributedLock '%s': outcome=acquired owner_fingerprint=%s "
                        "lease_seconds=%s pid=%s thread=%s",
                        self.name,
                        self._lock_fingerprint,
                        int(self.timeout_seconds),
                        os.getpid(),
                        threading.current_thread().name,
                    )
                    return True
                # SET NX returning false is a healthy contention result, not
                # a Redis outage. Inspect only existence/TTL; never expose token.
                self.mode = LockMode.CONTENDED
                self._redis_healthy = True
                try:
                    inspection = self.redis.inspect_distributed_lock(f"lock:{self.name}")
                    logger.info(
                        "DistributedLock '%s': outcome=contended key_exists=%s ttl_seconds=%s owner_fingerprint=%s",
                        self.name,
                        inspection.get("exists"),
                        inspection.get("ttl_seconds"),
                        inspection.get("owner_fingerprint"),
                    )
                except Exception as inspect_exc:
                    logger.warning(
                        "DistributedLock '%s': outcome=contended; lock inspection failed (%s)",
                        self.name,
                        type(inspect_exc).__name__,
                    )
                return False
            except Exception as exc:
                self._redis_healthy = False
                logger.warning(
                    "DistributedLock '%s': outcome=unavailable error_type=%s policy=%s",
                    self.name,
                    type(exc).__name__,
                    "no_local_fallback" if require_distributed or not self.allow_local_fallback else "degraded_local_allowed",
                )
                if require_distributed or not self.allow_local_fallback:
                    self.mode = LockMode.UNAVAILABLE
                    return False
        else:
            if require_distributed or not self.allow_local_fallback:
                self.mode = LockMode.UNAVAILABLE
                logger.warning(
                    "DistributedLock '%s': no Redis — refusing (require_distributed/no fallback)",
                    self.name,
                )
                return False

        # Local fallback (single process only)
        if self._thread_lock.acquire(blocking=False):
            self._lock_holder = "thread"
            self._lock_expires = time.monotonic() + self.timeout_seconds
            self.mode = LockMode.DEGRADED_LOCAL
            logger.debug(
                "DistributedLock '%s': acquired DEGRADED_LOCAL (not safe across instances)",
                self.name,
            )
            return True
        self.mode = LockMode.UNAVAILABLE
        return False

    def _start_heartbeat(self) -> None:
        """Renew an owned Redis lease while its worker process is alive."""
        if not self.auto_renew or not self.is_distributed or not self._lock_holder:
            return
        existing = self._heartbeat_thread
        if existing and existing.is_alive():
            return
        self._heartbeat_stop.clear()

        def _heartbeat() -> None:
            while not self._heartbeat_stop.wait(self.renew_interval_seconds):
                if not self.renew():
                    self._lease_lost = True
                    logger.error(
                        "DistributedLock '%s': lease heartbeat lost; critical action must fail closed",
                        self.name,
                    )
                    return

        self._heartbeat_thread = threading.Thread(
            target=_heartbeat,
            name=f"lock-heartbeat:{self.name}",
            daemon=True,
        )
        self._heartbeat_thread.start()

    @property
    def is_lease_valid(self) -> bool:
        """True only while this process still owns an unexpired Redis lease."""
        return (
            self.is_distributed
            and not self._lease_lost
            and bool(self._lock_holder)
            and not self.is_expired
        )

    def renew(self, timeout_seconds: Optional[float] = None) -> bool:
        """Renew a distributed lease without allowing a stale owner to extend it."""
        if not self.is_distributed or not self._lock_holder or self.redis is None:
            return False
        seconds = int(timeout_seconds if timeout_seconds is not None else self.timeout_seconds)
        if seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        try:
            ok = self.redis.compare_and_expire(f"lock:{self.name}", self._lock_holder, seconds)
            if ok:
                self._lock_expires = time.monotonic() + seconds
            else:
                self._lease_lost = True
                self.mode = LockMode.UNAVAILABLE
            return bool(ok)
        except Exception as exc:
            logger.warning("DistributedLock '%s': lease renewal failed: %s", self.name, exc)
            self._lease_lost = True
            self.mode = LockMode.UNAVAILABLE
            return False

    def release_if_fingerprint(
        self,
        expected_fingerprint: str,
        *,
        max_ttl_seconds: Optional[int] = None,
    ) -> bool:
        """Release one explicitly identified orphaned lease, never an arbitrary owner.

        This recovery path is intentionally opt-in: callers must provide the
        expected truncated SHA-1 fingerprint observed in operational logs.
        A TTL ceiling prevents deleting a fresh lease acquired by a live worker.
        """
        expected = str(expected_fingerprint or "").strip().lower()
        if (
            len(expected) != 12
            or any(char not in "0123456789abcdef" for char in expected)
            or self.redis is None
        ):
            return False

        key = f"lock:{self.name}"
        try:
            inspection = self.redis.inspect_distributed_lock(key)
            if not inspection or not inspection.get("exists"):
                return False
            if str(inspection.get("owner_fingerprint") or "").lower() != expected:
                return False

            ttl = inspection.get("ttl_seconds")
            if max_ttl_seconds is not None:
                try:
                    ttl_value = int(ttl)
                except (TypeError, ValueError):
                    return False
                if ttl_value <= 0 or ttl_value > int(max_ttl_seconds):
                    return False

            current = self.redis.get(key)
            if current is None:
                return False
            token = (
                current.decode("utf-8")
                if isinstance(current, (bytes, bytearray))
                else str(current)
            )
            actual = hashlib.sha1(token.encode("utf-8")).hexdigest()[:12]
            if actual != expected:
                return False

            compare_and_delete = getattr(self.redis, "compare_and_delete", None)
            if not callable(compare_and_delete):
                return False
            released = bool(compare_and_delete(key, token))
            if released:
                logger.warning(
                    "DistributedLock '%s': recovered orphaned lease "
                    "owner_fingerprint=%s ttl_seconds=%s",
                    self.name, expected, ttl,
                )
            return released
        except Exception as exc:
            logger.warning(
                "DistributedLock '%s': orphaned lease recovery failed (%s)",
                self.name, type(exc).__name__,
            )
            return False

    def release(self) -> None:
        self._heartbeat_stop.set()
        heartbeat = self._heartbeat_thread
        if heartbeat and heartbeat is not threading.current_thread():
            heartbeat.join(timeout=1.0)
        self._heartbeat_thread = None

        if self.redis is not None and self._lock_holder and self._lock_holder != "thread":
            try:
                if hasattr(self.redis, "compare_and_delete"):
                    deleted = bool(self.redis.compare_and_delete(f"lock:{self.name}", self._lock_holder))
                    logger.info(
                        "DistributedLock '%s': outcome=%s owner_fingerprint=%s",
                        self.name,
                        "released" if deleted else "release_not_owner",
                        self._lock_fingerprint or "unknown",
                    )
                else:
                    current = self.redis.get(f"lock:{self.name}")
                    if current is not None:
                        val = current.decode() if isinstance(current, (bytes, bytearray)) else str(current)
                        if val == self._lock_holder:
                            self.redis.delete(f"lock:{self.name}")
            except Exception as exc:
                logger.debug("DistributedLock release Redis error: %s", exc)
        elif self._lock_holder == "thread":
            try:
                self._thread_lock.release()
            except RuntimeError:
                pass

        self._lock_holder = None
        self._lock_fingerprint = None
        self._lock_expires = 0.0
        self.mode = LockMode.UNAVAILABLE

    @property
    def is_expired(self) -> bool:
        return time.monotonic() > self._lock_expires

    def __enter__(self) -> "DistributedLock":
        if not self.acquire():
            raise RuntimeError(f"Could not acquire lock '{self.name}' mode={self.mode.value}")
        return self

    def __exit__(self, *args) -> None:
        self.release()
