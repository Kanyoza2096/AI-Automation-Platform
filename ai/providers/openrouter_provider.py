"""OpenRouter provider restricted to free model routes.

No paid model can be selected through this adapter: configured model IDs must
be OpenRouter's free router or end in ':free'. The provider is opt-in and is
registered only when OPENROUTER_API_KEY is present.
"""
from __future__ import annotations

import logging
import os
import time

from ai.provider import AIProvider, AIRequest, AIResponse, ProviderCapability, remaining_request_timeout

logger = logging.getLogger("kanyoza.ai.openrouter")

_DEFAULT_FREE_MODEL = "openrouter/free"


def _free_model_from_env() -> str:
    candidate = (os.getenv("OPENROUTER_FREE_MODEL") or _DEFAULT_FREE_MODEL).strip()
    if candidate == "openrouter/free" or candidate.endswith(":free"):
        return candidate
    logger.warning(
        "Ignoring non-free OPENROUTER_FREE_MODEL; using %s",
        _DEFAULT_FREE_MODEL,
    )
    return _DEFAULT_FREE_MODEL


class OpenRouterProvider(AIProvider):
    """OpenRouter chat provider that cannot route to paid model IDs."""

    name = "openrouter"
    cost_per_1k_tokens = 0.0

    def __init__(self) -> None:
        self.api_key = os.getenv("OPENROUTER_API_KEY", "").strip()
        self.base_url = "https://openrouter.ai/api/v1"
        self._model = _free_model_from_env()
        self.timeout = max(5.0, min(float(os.getenv("OPENROUTER_TIMEOUT", "20")), 45.0))

    @property
    def model(self) -> str:
        return self._model

    @property
    def capabilities(self) -> set[ProviderCapability]:
        # Free-router model capabilities vary; advertise chat only.
        return {ProviderCapability.CHAT}

    def is_available(self) -> bool:
        return bool(self.api_key)

    def _execute(self, request: AIRequest) -> str:
        if not self.api_key:
            return ""
        try:
            import httpx

            payload = {
                "model": self.model,
                "messages": [{"role": "user", "content": request.prompt}],
                "max_tokens": max(1, min(int(request.max_tokens or 1024), 4096)),
                "temperature": request.temperature,
            }
            with httpx.Client(timeout=remaining_request_timeout(request, self.timeout)) as client:
                response = client.post(
                    f"{self.base_url}/chat/completions",
                    headers={
                        "Authorization": f"Bearer {self.api_key}",
                        "Content-Type": "application/json",
                        "HTTP-Referer": "https://kdo-commad-center.onrender.com",
                        "X-Title": "KDO",
                    },
                    json=payload,
                )
            if response.status_code != 200:
                logger.warning("OpenRouter HTTP %s", response.status_code)
                return ""
            data = response.json()
            content = (
                data.get("choices", [{}])[0]
                .get("message", {})
                .get("content", "")
            )
            return content.strip() if isinstance(content, str) else ""
        except Exception as exc:
            logger.warning("OpenRouter request failed: %s", type(exc).__name__)
            return ""


# Backwards-compatible import for existing integrations.
MistralProvider = OpenRouterProvider
