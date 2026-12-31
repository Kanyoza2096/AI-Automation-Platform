"""
KANYOZA AI ORCHESTRATOR v2.1 — Multi-Provider Failover Router.

v2.1:
  - DeepSeek as primary provider (free tier, generous limits)
  - Gemini as fallback
  - Groq + Mistral as additional fallbacks
  - Correct imports: services.gemini → ai.gemini_provider

v2.1.1 (2026-09-28):
  - `_emit_decision` no longer calls `get_event_bus()` if it is an
    async function. Previously the sync call created a coroutine that
    was never awaited, producing a RuntimeWarning and silently dropping
    every decision event. The new check inspects the function before
    calling it and either skips (async builds) or closes any created
    coroutine that cannot be scheduled.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from typing import Optional

from ai.provider import AIProvider, AIRequest, AIResponse, ProviderCapability
from core.events import ProviderFailedEvent
from core.event_bus import get_event_bus

logger = logging.getLogger(__name__)

_FAILOVER_COOLDOWN_S = 60
_DEFAULT_REQUEST_TIMEOUT_S = 30.0


@dataclass
class DecisionEvent:
    request_id: str
    capability: str
    chosen_provider: str
    cost_estimate: float
    latency_ms: int
    attempt_count: int
    success: bool
    model: str = ""
    error: Optional[str] = None
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class NoProviderAvailableError(Exception):
    def __init__(self, capability: str) -> None:
        self.capability = capability
        super().__init__(f"No eligible AI provider for capability: {capability}")


class AllProvidersExhaustedError(Exception):
    def __init__(self, capability: str, attempts: int) -> None:
        self.capability = capability
        self.attempts = attempts
        super().__init__(f"All providers exhausted for {capability} after {attempts} attempts")


class AIOrchestrator:
    """Routes AI requests with automatic failover, retries, and cost-aware selection."""

    def __init__(self, providers: list[AIProvider]) -> None:
        self._providers = providers
        self._lock = threading.Lock()
        self._cooldowns: dict[str, float] = {}

    def register(self, provider: AIProvider) -> None:
        with self._lock:
            self._providers.append(provider)
        logger.info("AIOrchestrator: registered provider '%s'", provider.name)

    def _eligible(self, provider: AIProvider, capability: ProviderCapability) -> bool:
        if not provider.supports(capability):
            return False
        if not provider.is_available():
            return False
        cooldown_until = self._cooldowns.get(provider.name, 0)
        if time.monotonic() < cooldown_until:
            return False
        return True

    def _rank(self, providers: list[AIProvider]) -> list[AIProvider]:
        return sorted(
            providers,
            key=lambda p: (getattr(p, 'cost_per_1k_tokens', float('inf')), p.name),
        )

    def execute(
        self,
        request: AIRequest,
        max_retries: int = 2,
        timeout_s: float = _DEFAULT_REQUEST_TIMEOUT_S,
    ) -> AIResponse:
        try:
            budget = float(timeout_s)
        except (TypeError, ValueError):
            raise ValueError("ai_request_timeout_invalid") from None
        if not (0 < budget < float("inf")):
            raise ValueError("ai_request_timeout_must_be_positive")
        deadline = time.monotonic() + budget
        request.metadata = dict(request.metadata or {})
        request.metadata["_kdo_deadline_monotonic"] = deadline

        with self._lock:
            candidates = [p for p in self._providers if self._eligible(p, request.capability)]

        if not candidates:
            self._emit_decision(
                request_id=request.id, capability=request.capability.value,
                chosen_provider="none", cost_estimate=0, latency_ms=0,
                attempt_count=0, success=False, error="No eligible providers",
            )
            raise NoProviderAvailableError(request.capability)

        ranked = self._rank(candidates)

        for provider in ranked:
            for attempt in range(1, max_retries + 1):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._emit_decision(
                        request_id=request.id, capability=request.capability.value,
                        chosen_provider=provider.name,
                        cost_estimate=getattr(provider, 'cost_per_1k_tokens', 0),
                        latency_ms=0, attempt_count=attempt - 1,
                        success=False, error="Overall request deadline exceeded",
                    )
                    raise TimeoutError("ai_request_deadline_exceeded")
                try:
                    start = time.monotonic()
                    response = provider.execute(request)
                    elapsed_ms = int((time.monotonic() - start) * 1000)
                    if time.monotonic() >= deadline:
                        raise TimeoutError("ai_request_deadline_exceeded")

                    if response.success:
                        self._emit_decision(
                            request_id=request.id, capability=request.capability.value,
                            chosen_provider=provider.name,
                            cost_estimate=getattr(provider, 'cost_per_1k_tokens', 0),
                            latency_ms=elapsed_ms, attempt_count=attempt,
                            success=True, model=response.model,
                        )
                        return response
                except Exception as exc:
                    logger.error(
                        "AIOrchestrator: %s raised %s (attempt %d/%d)",
                        provider.name, type(exc).__name__, attempt, max_retries,
                    )

            if deadline - time.monotonic() <= 0:
                self._emit_decision(
                    request_id=request.id, capability=request.capability.value,
                    chosen_provider=provider.name,
                    cost_estimate=getattr(provider, 'cost_per_1k_tokens', 0),
                    latency_ms=0, attempt_count=max_retries,
                    success=False, error="Overall request deadline exceeded",
                )
                raise TimeoutError("ai_request_deadline_exceeded")

            with self._lock:
                self._cooldowns[provider.name] = time.monotonic() + _FAILOVER_COOLDOWN_S

            self._emit_decision(
                request_id=request.id, capability=request.capability.value,
                chosen_provider=provider.name,
                cost_estimate=getattr(provider, 'cost_per_1k_tokens', 0),
                latency_ms=0, attempt_count=max_retries,
                success=False, error="Provider exhausted",
            )

            try:
                bus = self._get_sync_event_bus()
                if bus is not None and hasattr(bus, "publish_sync"):
                    bus.publish_sync(
                        ProviderFailedEvent(
                            provider=provider.name,
                            error="exhausted after retries",
                            capability=request.capability.value,
                        )
                    )
            except Exception:
                pass

        raise AllProvidersExhaustedError(request.capability, max_retries * len(ranked))

    async def execute_async(
        self, request: AIRequest, max_retries: int = 2,
        timeout_s: float = _DEFAULT_REQUEST_TIMEOUT_S,
    ) -> AIResponse:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, partial(self.execute, request, max_retries, timeout_s)
        )

    def chat(self, prompt: str, context: Optional[list] = None, **kw) -> str:
        req = AIRequest(prompt=prompt, capability=ProviderCapability.CHAT, context=context or [], **kw)
        return self.execute(req).text

    async def chat_async(self, prompt: str, context: Optional[list] = None, **kw) -> str:
        req = AIRequest(prompt=prompt, capability=ProviderCapability.CHAT, context=context or [], **kw)
        response = await self.execute_async(req)
        return response.text

    def generate_structured(self, prompt: str, **kw) -> str:
        req = AIRequest(
            prompt=prompt, capability=ProviderCapability.STRUCTURED_JSON,
            thinking_budget=0, max_tokens=2048, **kw,
        )
        return self.execute(req).text

    async def generate_structured_async(self, prompt: str, **kw) -> str:
        req = AIRequest(
            prompt=prompt, capability=ProviderCapability.STRUCTURED_JSON,
            thinking_budget=0, max_tokens=2048, **kw,
        )
        response = await self.execute_async(req)
        return response.text

    def health(self) -> dict:
        with self._lock:
            providers = list(self._providers)
        return {
            p.name: {
                "available": p.is_available(),
                "capabilities": [c.value for c in p.capabilities],
                "cost_per_1k": getattr(p, 'cost_per_1k_tokens', None),
                "in_cooldown": time.monotonic() < self._cooldowns.get(p.name, 0),
            }
            for p in providers
        }

    # ─────────────────────────────────────────────────────────────────────
    # Internal helpers
    # ─────────────────────────────────────────────────────────────────────

    @staticmethod
    def _get_sync_event_bus():
        """
        Return the event bus if `get_event_bus` is a SYNC function.

        If `get_event_bus` is an async function, calling it would create a
        coroutine that cannot be awaited from a sync context. We return None
        in that case so callers can skip emission gracefully rather than
        emitting a RuntimeWarning.
        """
        try:
            if inspect.iscoroutinefunction(get_event_bus):
                return None
            bus = get_event_bus()
            if inspect.iscoroutine(bus):
                # Defense-in-depth: if it still returned a coroutine
                # (e.g. wrapped in functools.partial or a decorated sync
                # function), close it to suppress the warning.
                try:
                    bus.close()
                except Exception:
                    pass
                return None
            return bus
        except Exception:
            return None

    def _emit_decision(
        self, request_id: str, capability: str, chosen_provider: str,
        cost_estimate: float, latency_ms: int, attempt_count: int,
        success: bool, model: str = "", error: Optional[str] = None,
    ) -> None:
        """
        Best-effort decision event emission.

        Never raises, never emits RuntimeWarning. If the event bus is
        unavailable or async-only in this build, the event is dropped.
        """
        try:
            event = DecisionEvent(
                request_id=request_id, capability=capability,
                chosen_provider=chosen_provider, cost_estimate=cost_estimate,
                latency_ms=latency_ms, attempt_count=attempt_count,
                success=success, model=model, error=error,
            )

            bus = self._get_sync_event_bus()
            if bus is None:
                return

            if hasattr(bus, "publish_sync"):
                bus.publish_sync("ai.decision", event)
                return

            if hasattr(bus, "publish"):
                result = bus.publish("ai.decision", event)
                if inspect.iscoroutine(result):
                    # Sync caller, async publish. Schedule on running loop,
                    # otherwise close to suppress the unawaited warning.
                    try:
                        loop = asyncio.get_running_loop()
                        loop.create_task(result)
                    except RuntimeError:
                        try:
                            result.close()
                        except Exception:
                            pass
        except Exception:
            # Decision events are observational; never let them break the
            # request path.
            pass


# ---------------------------------------------------------------------------
# FACTORY
# ---------------------------------------------------------------------------

def create_default_orchestrator() -> AIOrchestrator:
    """Create the legacy orchestrator with OpenRouter free as primary."""
    providers: list[AIProvider] = []

    # OpenRouter free router is primary; it is never configured with paid IDs.
    try:
        from ai.providers.openrouter_provider import OpenRouterProvider
        openrouter = OpenRouterProvider()
        if openrouter.is_available():
            providers.append(openrouter)
            logger.info("AIOrchestrator: registered OpenRouter free route (primary)")
    except Exception as exc:
        logger.warning("AIOrchestrator: OpenRouter registration failed: %s", exc)

    # Existing non-Gemini fallbacks remain available when configured.
    try:
        from ai.deepseek_provider import DeepSeekProvider
        deepseek = DeepSeekProvider()
        if deepseek.is_available():
            providers.append(deepseek)
            logger.info("AIOrchestrator: registered DeepSeek fallback")
    except Exception as exc:
        logger.warning("AIOrchestrator: DeepSeek registration failed: %s", exc)

    try:
        from ai.providers.groq_provider import GroqProvider
        groq = GroqProvider()
        if groq.is_available():
            providers.append(groq)
            logger.info("AIOrchestrator: registered Groq fallback")
    except Exception as exc:
        logger.debug("AIOrchestrator: Groq not configured: %s", exc)

    if not providers:
        logger.warning("AIOrchestrator: NO providers registered!")
    else:
        logger.info("AIOrchestrator: %d providers ready", len(providers))
    return AIOrchestrator(providers)


__all__ = [
    "AIOrchestrator",
    "DecisionEvent",
    "NoProviderAvailableError",
    "AllProvidersExhaustedError",
    "create_default_orchestrator",
]
