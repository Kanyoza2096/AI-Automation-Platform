"""NVIDIA NIM hosted inference adapter for KDO's provider-neutral AI port.

The adapter targets NVIDIA Build's OpenAI-compatible chat-completions API.
It returns interpretation evidence only; it has no execution or Action Kernel
capability. Both approved KDO model IDs share the same NVIDIA endpoint/key.
"""
from __future__ import annotations

import json
import os
from typing import Any, Optional

import httpx

from services.ai_provider import AIReceipt, AIUsage, request_fingerprint


NVIDIA_NIM_BASE_URL = "https://integrate.api.nvidia.com/v1"
NEMOTRON_MODEL = "nvidia/nemotron-3.5-super-vl-120b-a12b"
NEMOTRON_ULTRA_MODEL = "nvidia/nemotron-3-ultra-550b-a55b"
LAGUNA_MODEL = "poolside/laguna-xs-2.1"
SUPPORTED_MODELS = frozenset({NEMOTRON_MODEL, NEMOTRON_ULTRA_MODEL, LAGUNA_MODEL})


def _normalize_finish_reason(value: Any) -> Optional[str]:
    if value is None:
        return None
    normalized = str(value).strip().lower()
    if not normalized:
        return None
    return {
        "stop": "stop",
        "length": "length",
        "max_tokens": "length",
        "max_output_tokens": "length",
        "tool_calls": "tool_calls",
        "tool_call": "tool_calls",
        "function_call": "tool_calls",
        "content_filter": "content_filter",
    }.get(normalized, "other")


def _parse_content(payload: Any) -> tuple[str, Optional[dict[str, Any]], Optional[AIUsage], Optional[str]]:
    choices = payload.get("choices") if isinstance(payload, dict) else None
    first = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
    message = first.get("message") if isinstance(first.get("message"), dict) else {}
    raw = message.get("content") or ""
    if isinstance(raw, list):
        raw = "".join(
            str(part.get("text") or "")
            for part in raw
            if isinstance(part, dict) and (part.get("type") in (None, "text"))
        )
    raw = raw.strip() if isinstance(raw, str) else ""

    structured = None
    candidate = raw
    if candidate.startswith(chr(96) * 3):
        candidate = candidate.strip(chr(96)).strip()
        if candidate.lower().startswith("json"):
            candidate = candidate[4:].strip()
    try:
        parsed = json.loads(candidate) if candidate else None
        if isinstance(parsed, dict):
            structured = parsed
    except (TypeError, ValueError):
        pass

    usage_data = payload.get("usage") if isinstance(payload, dict) else None
    usage = None
    if isinstance(usage_data, dict):
        usage = AIUsage(
            prompt_tokens=usage_data.get("prompt_tokens"),
            completion_tokens=usage_data.get("completion_tokens"),
            total_tokens=usage_data.get("total_tokens"),
            cost=usage_data.get("cost"),
        )
    return raw, structured, usage, _normalize_finish_reason(first.get("finish_reason"))


class NvidiaNIMAdapter:
    """OpenAI-compatible NVIDIA hosted inference adapter."""

    provider = "nvidia_nim"
    DEFAULT_MODEL = NEMOTRON_MODEL
    DEFAULT_TIMEOUT = 90.0
    DEFAULT_BASE_URL = NVIDIA_NIM_BASE_URL

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        model: str = DEFAULT_MODEL,
        client: Optional[httpx.Client] = None,
        timeout: float = DEFAULT_TIMEOUT,
        base_url: Optional[str] = None,
    ):
        configured_key = (
            api_key
            if api_key is not None
            else os.getenv("NVIDIA_NIM_API_KEY", "").strip()
            or os.getenv("NVIDIA_API_KEY", "").strip()
        )
        self._api_key = str(configured_key or "").strip()
        if not self._api_key:
            raise ValueError("NVIDIA_NIM_API_KEY is required")
        selected_model = (model or self.DEFAULT_MODEL).strip()
        if selected_model not in SUPPORTED_MODELS:
            raise ValueError(f"unsupported NVIDIA NIM model {selected_model!r}")
        self.model = selected_model
        self.base_url = (base_url or self.DEFAULT_BASE_URL).strip().rstrip("/")
        if not self.base_url.startswith("https://"):
            raise ValueError("NVIDIA NIM base_url must use HTTPS")
        self.timeout = max(5.0, min(float(timeout), 180.0))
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
            "User-Agent": "KDO-AI-Provider-Fabric/1.0",
        }

    def analyze(
        self,
        *,
        user_prompt: str,
        system_prompt: str = "",
        model: Optional[str] = None,
        correlation_id: str,
        structured: bool = False,
        timeout: Optional[float] = None,
        temperature: Optional[float] = None,
        max_output_tokens: Optional[int] = None,
    ) -> AIReceipt:
        selected_model = (model or self.model).strip()
        if selected_model not in SUPPORTED_MODELS:
            raise ValueError(f"unsupported NVIDIA NIM model {selected_model!r}")
        fingerprint = request_fingerprint(
            model=selected_model,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
        )
        messages = []
        if system_prompt.strip():
            messages.append({"role": "system", "content": system_prompt})
        prompt = user_prompt
        if structured:
            prompt += "\nReturn only one valid JSON object. Do not include markdown."
        messages.append({"role": "user", "content": prompt})

        body: dict[str, Any] = {
            "model": selected_model,
            "messages": messages,
            "stream": False,
        }
        if isinstance(temperature, (int, float)) and temperature >= 0:
            body["temperature"] = float(temperature)
        if isinstance(max_output_tokens, int) and max_output_tokens > 0:
            body["max_tokens"] = max_output_tokens
        if selected_model == NEMOTRON_MODEL:
            # Keep the new reasoning model within KDO's existing bounded
            # response budgets while retaining its reasoning capability.
            body["reasoning_effort"] = "low"
        if structured:
            body["response_format"] = {"type": "json_object"}

        try:
            response = self.client.post(
                f"{self.base_url}/chat/completions",
                headers=self._headers(),
                json=body,
                timeout=min(self.timeout, float(timeout)) if timeout is not None else self.timeout,
            )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            return AIReceipt(
                status="uncertain", provider=self.provider, model=selected_model,
                raw_output="", structured_output=None, usage=None,
                correlation_id=correlation_id, request_fingerprint=fingerprint,
                error=f"transport failure: {type(exc).__name__}: {str(exc)[:240]}",
            )

        if response.status_code == 429 or response.status_code >= 500 or response.status_code in (408, 425):
            return AIReceipt(
                status="uncertain", provider=self.provider, model=selected_model,
                raw_output="", structured_output=None, usage=None,
                correlation_id=correlation_id, request_fingerprint=fingerprint,
                error=f"NVIDIA NIM HTTP {response.status_code}",
            )
        if response.status_code >= 400:
            return AIReceipt(
                status="failed", provider=self.provider, model=selected_model,
                raw_output="", structured_output=None, usage=None,
                correlation_id=correlation_id, request_fingerprint=fingerprint,
                error=f"NVIDIA NIM HTTP {response.status_code}",
            )

        try:
            raw, structured_output, usage, finish_reason = _parse_content(response.json())
        except (ValueError, TypeError) as exc:
            return AIReceipt(
                status="failed", provider=self.provider, model=selected_model,
                raw_output="", structured_output=None, usage=None,
                correlation_id=correlation_id, request_fingerprint=fingerprint,
                error=f"invalid NVIDIA NIM response: {type(exc).__name__}",
            )

        if not raw:
            return AIReceipt(
                status="failed", provider=self.provider, model=selected_model,
                raw_output="", structured_output=structured_output, usage=usage,
                correlation_id=correlation_id, request_fingerprint=fingerprint,
                error="NVIDIA NIM returned empty output", finish_reason=finish_reason,
            )

        return AIReceipt(
            status="succeeded", provider=self.provider, model=selected_model,
            raw_output=raw, structured_output=structured_output, usage=usage,
            correlation_id=correlation_id, request_fingerprint=fingerprint,
            finish_reason=finish_reason,
        )


__all__ = [
    "NvidiaNIMAdapter",
    "NVIDIA_NIM_BASE_URL",
    "NEMOTRON_MODEL",
    "NEMOTRON_ULTRA_MODEL",
    "LAGUNA_MODEL",
    "SUPPORTED_MODELS",
]
