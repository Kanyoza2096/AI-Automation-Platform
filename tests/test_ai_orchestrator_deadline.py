import time

import pytest

from ai.orchestrator import AIOrchestrator
from ai.provider import (
    AIProvider,
    AIRequest,
    AIResponse,
    ProviderCapability,
    remaining_request_timeout,
)


class SlowFailingProvider(AIProvider):
    name = "slow"
    model = "slow-test"
    capabilities = {ProviderCapability.CHAT}
    cost_per_1k_tokens = 0.0

    def is_available(self):
        return True

    def _execute(self, request):
        # Simulate a provider implementation consuming its own bounded request
        # window and returning a failed response after the shared deadline.
        remaining = remaining_request_timeout(request, 1.0)
        time.sleep(min(remaining + 0.01, 0.05))
        return ""


class MustNotStartProvider(AIProvider):
    name = "fallback"
    model = "fallback-test"
    capabilities = {ProviderCapability.CHAT}
    cost_per_1k_tokens = 0.0

    def __init__(self):
        self.calls = 0

    def is_available(self):
        return True

    def _execute(self, request):
        self.calls += 1
        return "unexpected"


def test_orchestrator_shares_one_deadline_across_retries_and_fallbacks():
    fallback = MustNotStartProvider()
    orchestrator = AIOrchestrator([SlowFailingProvider(), fallback])
    # Make the test's intended primary/fallback order independent of ranking telemetry.
    orchestrator._rank = lambda providers: list(providers)

    with pytest.raises(TimeoutError, match="ai_request_deadline_exceeded"):
        orchestrator.execute(
            AIRequest(prompt="test", capability=ProviderCapability.CHAT),
            max_retries=3,
            timeout_s=0.02,
        )

    assert fallback.calls == 0


def test_remaining_request_timeout_uses_absolute_monotonic_deadline():
    request = AIRequest(prompt="test")
    request.metadata["_kdo_deadline_monotonic"] = time.monotonic() + 0.05

    remaining = remaining_request_timeout(request, 10.0)

    assert 0 < remaining <= 0.05
