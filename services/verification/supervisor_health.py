"""Read-only bridge from the platform health API to the private verifier."""

from __future__ import annotations

import asyncio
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
