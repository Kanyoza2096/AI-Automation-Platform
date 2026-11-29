"""Free-only OpenRouter adapter for KDO's AI provider fabric.

The route is opt-in and cannot select paid model IDs. Provider output is
interpretation evidence only; KDO validates structured payloads downstream.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any, Optional

import httpx

from services.ai_provider import AIReceipt, AIUsage, request_fingerprint

logger = logging.getLogger("kanyoza.ai_fabric.openrouter")


def _is_free_model(model: str) -> bool:
    candidate = (model or "").strip()
    return candidate == "openrouter/free" or candidate.endswith(":free")


class OpenRouterAIAdapter:
    provider = "openrouter"
    DEFAULT_MODEL = "openrouter/free"
    DEFAULT_TIMEOUT = 20.0
    DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"

    def __init__(
        self,
        *,
        api_key: str,
        model: str = DEFAULT_MODEL,
        client: Optional[httpx.Client] = None,
        timeout: float = DEFAULT_TIMEOUT,
        base_url: Optional[str] = None,
    ):
        if not api_key or not api_key.strip():
            raise ValueError("OpenRouter API key is required")
        selected_model = (model or self.DEFAULT_MODEL).strip()
        if not _is_free_model(selected_model):
            raise ValueError("OpenRouter AI-fabric adapter accepts free models only")
        self._api_key = api_key.strip()
        self.model = selected_model
        self.base_url = (base_url or self.DEFAULT_BASE_URL).rstrip("/")
        self.timeout = max(5.0, min(float(timeout), 45.0))
        self._owns_client = client is None
        self.client = client or httpx.Client(timeout=self.timeout)

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "HTTP-Referer": "https://kdo-commad-center.onrender.com",
            "X-Title": "KDO",
        }

    @staticmethod
    def _parse_content(payload: Any) -> tuple[str, Optional[dict[str, Any]], Optional[AIUsage]]:
        if not isinstance(payload, dict):
            return "", None, None
        choices = payload.get("choices")
        raw = ""
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            message = choices[0].get("message")
            if isinstance(message, dict):
                content = message.get("content")
                if isinstance(content, str):
                    raw = content
        structured = None
        try:
            parsed = json.loads(raw.strip()) if raw.strip() else None
            if isinstance(parsed, dict):
                structured = parsed
        except (TypeError, ValueError):
            structured = None
        usage_data = payload.get("usage")
        usage = None
        if isinstance(usage_data, dict):
            usage = AIUsage(
                prompt_tokens=usage_data.get("prompt_tokens"),
                completion_tokens=usage_data.get("completion_tokens"),
                total_tokens=usage_data.get("total_tokens"),
                cost=usage_data.get("cost"),
            )
        return raw, structured, usage

    @staticmethod
    def _finish_reason(payload: Any) -> Optional[str]:
        if not isinstance(payload, dict):
            return None
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            return None
        value = str(choices[0].get("finish_reason") or "").strip().lower()
        if value in {"stop", "length", "content_filter", "tool_calls"}:
            return value
        return "other" if value else None

    def analyze(
        self,
        *,
        user_prompt: str,
        system_prompt: str = "",
        model: Optional[str] = None,
        correlation_id: str,
        structured: bool = False,
        temperature: Optional[float] = None,
        max_output_tokens: Optional[int] = None,
    ) -> AIReceipt:
        selected_model = (model or self.model).strip()
        if not _is_free_model(selected_model):
            return AIReceipt(
                status="failed", provider=self.provider, model=selected_model,
                raw_output="", structured_output=None, usage=None,
                correlation_id=correlation_id,
                request_fingerprint=request_fingerprint(
                    model=selected_model, system_prompt=system_prompt, user_prompt=user_prompt,
                ),
                error="OpenRouter AI-fabric adapter accepts free models only",
            )
        fingerprint = request_fingerprint(
            model=selected_model, system_prompt=system_prompt, user_prompt=user_prompt,
        )
        messages = []
        if system_prompt.strip():
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": user_prompt})
        payload: dict[str, Any] = {
            "model": selected_model,
            "messages": messages,
            "stream": False,
            "max_tokens": max(1, min(int(max_output_tokens or 1024), 4096)),
        }
        if isinstance(temperature, (int, float)) and temperature >= 0:
            payload["temperature"] = float(temperature)
        if structured:
            payload["response_format"] = {"type": "json_object"}

        try:
            response = self.client.post(
                f"{self.base_url}/chat/completions",
                headers=self._headers(),
                json=payload,
                timeout=self.timeout,
            )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            return AIReceipt(
                status="uncertain", provider=self.provider, model=selected_model,
                raw_output="", structured_output=None, usage=None,
                correlation_id=correlation_id, request_fingerprint=fingerprint,
                error=f"transport failure: {type(exc).__name__}",
            )
        if response.status_code == 429 or response.status_code >= 500:
            return AIReceipt(
                status="uncertain", provider=self.provider, model=selected_model,
                raw_output="", structured_output=None, usage=None,
                correlation_id=correlation_id, request_fingerprint=fingerprint,
                error=f"OpenRouter HTTP {response.status_code}",
            )
        if response.status_code >= 400:
            return AIReceipt(
                status="failed", provider=self.provider, model=selected_model,
                raw_output="", structured_output=None, usage=None,
                correlation_id=correlation_id, request_fingerprint=fingerprint,
                error=f"OpenRouter HTTP {response.status_code}",
            )
        try:
            body = response.json()
            raw, structured_output, usage = self._parse_content(body)
            finish_reason = self._finish_reason(body)
        except (ValueError, TypeError) as exc:
            return AIReceipt(
                status="failed", provider=self.provider, model=selected_model,
                raw_output="", structured_output=None, usage=None,
                correlation_id=correlation_id, request_fingerprint=fingerprint,
                error=f"invalid AI response: {type(exc).__name__}",
            )
        if not raw.strip():
            return AIReceipt(
                status="failed", provider=self.provider, model=selected_model,
                raw_output="", structured_output=structured_output, usage=usage,
                correlation_id=correlation_id, request_fingerprint=fingerprint,
                error="OpenRouter returned empty output", finish_reason=finish_reason,
            )
        logger.info(
            "OpenRouter response received correlation_id=%s model=%s finish_reason=%s",
            correlation_id, selected_model, finish_reason or "unknown",
        )
        return AIReceipt(
            status="succeeded", provider=self.provider, model=selected_model,
            raw_output=raw, structured_output=structured_output, usage=usage,
            correlation_id=correlation_id, request_fingerprint=fingerprint,
            finish_reason=finish_reason,
        )
