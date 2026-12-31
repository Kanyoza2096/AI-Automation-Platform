"""OpenRouter adapter for KDO's provider-neutral AI receipt contract.

Only OpenRouter's free router or explicitly :free model IDs are accepted.
The adapter supports chat and JSON-mode structured interpretation. KDO's
downstream validators remain authoritative; model output never grants action
or deployment authority.
"""
from __future__ import annotations

import json
import os
from typing import Any, Optional

import httpx

from services.ai_provider import AIReceipt, AIUsage, request_fingerprint


_DEFAULT_MODEL = "openrouter/free"


def _free_model(candidate: Optional[str]) -> str:
    value = (candidate or _DEFAULT_MODEL).strip()
    return value if value == _DEFAULT_MODEL or value.endswith(":free") else _DEFAULT_MODEL


class OpenRouterAIAdapter:
    provider = "openrouter"
    DEFAULT_TIMEOUT = 25.0

    def __init__(
        self, *, api_key: Optional[str] = None, model: str = _DEFAULT_MODEL,
        client: Optional[httpx.Client] = None, timeout: float = DEFAULT_TIMEOUT,
        base_url: str = "https://openrouter.ai/api/v1",
    ):
        self._api_key = (api_key if api_key is not None else os.getenv("OPENROUTER_API_KEY", "")).strip()
        self.model = _free_model(model or os.getenv("OPENROUTER_FREE_MODEL"))
        self.timeout = max(5.0, min(float(timeout), 45.0))
        self.base_url = base_url.rstrip("/")
        self._owns_client = client is None
        self.client = client or httpx.Client(timeout=min(self.timeout, float(timeout)) if timeout is not None else self.timeout)

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    @staticmethod
    def _parse(payload: Any) -> tuple[str, Optional[dict[str, Any]], Optional[AIUsage], Optional[str]]:
        choices = payload.get("choices") if isinstance(payload, dict) else None
        message = choices[0].get("message", {}) if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
        raw = message.get("content") or ""
        if isinstance(raw, list):
            raw = "".join(str(part.get("text", "")) for part in raw if isinstance(part, dict))
        raw = raw.strip() if isinstance(raw, str) else ""
        structured = None
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                structured = parsed
        except (TypeError, ValueError):
            pass
        usage_data = payload.get("usage") if isinstance(payload, dict) else None
        usage = AIUsage(
            prompt_tokens=usage_data.get("prompt_tokens"),
            completion_tokens=usage_data.get("completion_tokens"),
            total_tokens=usage_data.get("total_tokens"),
            cost=usage_data.get("cost"),
        ) if isinstance(usage_data, dict) else None
        finish = choices[0].get("finish_reason") if isinstance(choices, list) and choices and isinstance(choices[0], dict) else None
        finish = {"stop":"stop", "length":"length", "content_filter":"content_filter"}.get(str(finish).lower(), "other" if finish else None)
        return raw, structured, usage, finish

    def analyze(
        self, *, user_prompt: str, system_prompt: str = "", model: Optional[str] = None,
        correlation_id: str, structured: bool = False,
        timeout: Optional[float] = None,
        temperature: Optional[float] = None, max_output_tokens: Optional[int] = None,
        response_schema: Optional[dict[str, Any]] = None,
    ) -> AIReceipt:
        selected = _free_model(model or self.model)
        fingerprint = request_fingerprint(model=selected, system_prompt=system_prompt, user_prompt=user_prompt)
        messages = []
        if system_prompt.strip():
            messages.append({"role":"system", "content":system_prompt})
        prompt = user_prompt + ("\nReturn exactly one valid JSON object. No markdown or commentary." if structured else "")
        messages.append({"role":"user", "content":prompt})
        body: dict[str, Any] = {"model":selected, "messages":messages, "stream":False,
                               "max_tokens":max(1, min(int(max_output_tokens or 2048), 4096))}
        if temperature is not None:
            body["temperature"] = float(temperature)
        if structured:
            body["response_format"] = {"type":"json_object"}
        headers = {"Authorization":f"Bearer {self._api_key}", "Content-Type":"application/json",
                   "HTTP-Referer":"https://kdo-command-center.pages.dev", "X-Title":"KDO"}
        if not self._api_key:
            return AIReceipt(status="failed", provider=self.provider, model=selected, raw_output="",
                             structured_output=None, usage=None, correlation_id=correlation_id,
                             request_fingerprint=fingerprint, error="OPENROUTER_API_KEY not configured")
        try:
            request_timeout = self.timeout if timeout is None else min(self.timeout, float(timeout))
            if request_timeout <= 0:
                raise ValueError("openrouter_request_timeout_must_be_positive")
            response = self.client.post(
                f"{self.base_url}/chat/completions",
                headers=headers,
                json=body,
                timeout=request_timeout,
            )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            return AIReceipt(status="uncertain", provider=self.provider, model=selected, raw_output="",
                             structured_output=None, usage=None, correlation_id=correlation_id,
                             request_fingerprint=fingerprint, error=f"OpenRouter transport failure: {type(exc).__name__}")
        if response.status_code >= 500 or response.status_code == 429:
            status = "uncertain"
        elif response.status_code >= 400:
            status = "failed"
        else:
            status = "succeeded"
        if status != "succeeded":
            return AIReceipt(status=status, provider=self.provider, model=selected, raw_output="",
                             structured_output=None, usage=None, correlation_id=correlation_id,
                             request_fingerprint=fingerprint, error=f"OpenRouter HTTP {response.status_code}")
        try:
            raw, parsed, usage, finish = self._parse(response.json())
        except (ValueError, TypeError) as exc:
            return AIReceipt(status="failed", provider=self.provider, model=selected, raw_output="",
                             structured_output=None, usage=None, correlation_id=correlation_id,
                             request_fingerprint=fingerprint, error=f"invalid OpenRouter response: {type(exc).__name__}")
        if not raw:
            return AIReceipt(status="failed", provider=self.provider, model=selected, raw_output="",
                             structured_output=None, usage=usage, correlation_id=correlation_id,
                             request_fingerprint=fingerprint, error="OpenRouter returned empty output")
        if structured and parsed is None:
            return AIReceipt(status="failed", provider=self.provider, model=selected, raw_output=raw,
                             structured_output=None, usage=usage, correlation_id=correlation_id,
                             request_fingerprint=fingerprint, error="OpenRouter returned invalid structured JSON",
                             finish_reason=finish)
        return AIReceipt(status="succeeded", provider=self.provider, model=selected, raw_output=raw,
                         structured_output=parsed, usage=usage, correlation_id=correlation_id,
                         request_fingerprint=fingerprint, finish_reason=finish)
