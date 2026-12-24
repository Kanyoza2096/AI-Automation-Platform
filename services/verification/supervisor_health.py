"""Read-only readiness bridges for the KDO verification engine.

``VerificationReadinessProbe`` polls a loopback verifier process. It remains
available for deployments that still run the verifier separately.

``InProcessVerificationReadinessProbe`` runs the same non-mutating probes
directly when the verifier is composed into the main application, so readiness
no longer depends on a second process being reachable.
"""

from __future__ import annotations

import asyncio
import inspect
import time
from typing import Any, Callable

import httpx


_ALLOWED_CHECK_NAMES = frozenset({"database", "registry", "dpop_redis", "reviewer"})


class VerificationReadinessProbe:
    """Poll the loopback-only verifier readiness endpoint with a short cache.

    The verifier remains bound to 127.0.0.1. Only allow-listed check names and
    normalized statuses are returned to the platform health response; arbitrary
    response fields, unknown check names, and exception text are never forwarded.
    """

    def __init__(
        self,
        *,
        url: str = "http://127.0.0.1:10001/health/ready",
        timeout_seconds: float = 3.0,
        cache_seconds: float = 10.0,
        client_factory: Callable[..., Any] = httpx.AsyncClient,
    ) -> None:
        self._url = url
        self._timeout_seconds = timeout_seconds
        self._cache_seconds = cache_seconds
        self._client_factory = client_factory
        self._cached_at = 0.0
        self._cached_result: dict[str, Any] | None = None
        self._lock = asyncio.Lock()

    async def check(self) -> dict[str, Any]:
        now = time.monotonic()
        if self._cached_result is not None and now - self._cached_at < self._cache_seconds:
            return dict(self._cached_result)

        async with self._lock:
            now = time.monotonic()
            if self._cached_result is not None and now - self._cached_at < self._cache_seconds:
                return dict(self._cached_result)

            try:
                async with self._client_factory(timeout=self._timeout_seconds) as client:
                    response = await client.get(self._url)
                payload = response.json()
                raw_checks = payload.get("checks", {}) if isinstance(payload, dict) else {}
                checks = {
                    name: ("ok" if value == "ok" else "unavailable")
                    for name, value in raw_checks.items()
                    if name in _ALLOWED_CHECK_NAMES and isinstance(value, str)
                } if isinstance(raw_checks, dict) else {}

                if response.status_code == 200 and isinstance(payload, dict) and payload.get("status") == "ready":
                    status = "ready"
                elif response.status_code == 503 or (
                    isinstance(payload, dict) and payload.get("status") == "not_ready"
                ):
                    status = "not_ready"
                else:
                    status = "unavailable"
                result = {"status": status, "checks": checks}
            except Exception:
                result = {
                    "status": "unavailable",
                    "checks": {},
                    "reason": "private_probe_unreachable",
                }

            self._cached_result = result
            self._cached_at = time.monotonic()
            return dict(result)


class UnconfiguredVerificationProbe:
    """Readiness projection for a process that does not host the verifier.

    The status is explicitly ``not_configured`` rather than ``ready``. Callers
    that surface this value must never treat it as a successful verification.
    """

    def __init__(self, *, reason: str = "in_process_verification_not_configured") -> None:
        self._reason = str(reason or "in_process_verification_not_configured")

    async def check(self) -> dict[str, Any]:
        return {"status": "not_configured", "checks": {}, "reason": self._reason}


class InProcessVerificationReadinessProbe:
    """Run verifier readiness probes inside the current process.

    Sync probes run in a worker thread so a slow database or Redis check cannot
    block the event loop. Results are cached for a short window and only
    allow-listed check names are returned.
    """

    def __init__(
        self,
        probes: dict[str, Any],
        *,
        cache_seconds: float = 10.0,
    ) -> None:
        self._probes = dict(probes)
        self._cache_seconds = cache_seconds
        self._cached_at = 0.0
        self._cached_result: dict[str, Any] | None = None
        self._lock = asyncio.Lock()

    async def _run_probe(self, probe: Any) -> bool:
        try:
            if inspect.iscoroutinefunction(probe):
                await probe()
            else:
                result = await asyncio.to_thread(probe)
                if inspect.isawaitable(result):
                    await result
            return True
        except Exception:
            return False

    async def _evaluate(self) -> dict[str, Any]:
        checks: dict[str, str] = {}
        for name, probe in self._probes.items():
            if name not in _ALLOWED_CHECK_NAMES:
                continue
            checks[name] = "ok" if await self._run_probe(probe) else "unavailable"
        ready = bool(checks) and all(value == "ok" for value in checks.values())
        return {"status": "ready" if ready else "not_ready", "checks": checks}

    async def check(self) -> dict[str, Any]:
        now = time.monotonic()
        if self._cached_result is not None and now - self._cached_at < self._cache_seconds:
            return dict(self._cached_result)

        async with self._lock:
            now = time.monotonic()
            if self._cached_result is not None and now - self._cached_at < self._cache_seconds:
                return dict(self._cached_result)

            result = await self._evaluate()
            self._cached_result = result
            self._cached_at = time.monotonic()
            return dict(result)


__all__ = [
    "InProcessVerificationReadinessProbe",
    "UnconfiguredVerificationProbe",
    "VerificationReadinessProbe",
]
