"""Least-privilege Gmail API client for personal Email Triage and safe cleanup.

Only message reads and reversible Trash/Untrash operations are exposed; sending, drafting, archiving, permanent deletion and label editing are intentionally unavailable.
All message content is treated as untrusted input by the classifier.
"""
from __future__ import annotations

import base64
import html
import logging
import os
import re
from email.header import decode_header, make_header
from typing import Any, Mapping
from urllib.parse import urlencode, urlparse

import httpx


# Production logging is configured only for the kanyoza.* namespace.
logger = logging.getLogger("kanyoza.email_triage.gmail")


class GmailClientError(RuntimeError):
    """A bounded, safe-to-display Google API failure."""


class GmailClient:
    SCOPES = (
        "openid",
        "email",
        "https://www.googleapis.com/auth/gmail.modify",
    )
    AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
    TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
    USERINFO_ENDPOINT = "https://openidconnect.googleapis.com/v1/userinfo"
    GMAIL_API = "https://gmail.googleapis.com/gmail/v1"

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        http_client: Any | None = None,
    ) -> None:
        self.client_id = str(client_id or "").strip()
        self.client_secret = str(client_secret or "").strip()
        self.redirect_uri = str(redirect_uri or "").strip()
        if not self.client_id or not self.client_secret or not self.redirect_uri:
            raise GmailClientError("google_oauth_not_configured")
        parsed_redirect = urlparse(self.redirect_uri)
        local_http = parsed_redirect.scheme == "http" and parsed_redirect.hostname in {"localhost", "127.0.0.1", "::1"}
        if parsed_redirect.scheme != "https" and not local_http:
            raise GmailClientError("google_oauth_redirect_uri_invalid")
        if not parsed_redirect.netloc or parsed_redirect.username or parsed_redirect.password or parsed_redirect.fragment:
            raise GmailClientError("google_oauth_redirect_uri_invalid")
        self._owns_client = http_client is None
        self._http = http_client or httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=8.0))

    @classmethod
    def from_env(cls, *, http_client: Any | None = None) -> "GmailClient":
        return cls(
            client_id=os.getenv("GOOGLE_OAUTH_CLIENT_ID", ""),
            client_secret=os.getenv("GOOGLE_OAUTH_CLIENT_SECRET", ""),
            redirect_uri=os.getenv("GOOGLE_OAUTH_REDIRECT_URI", ""),
            http_client=http_client,
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._http.aclose()

    def authorization_url(self, state: str) -> str:
        if not state or len(state) > 256:
            raise GmailClientError("oauth_state_invalid")
        params = {
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "scope": " ".join(self.SCOPES),
            "access_type": "offline",
            "prompt": "consent select_account",
            "state": state,
        }
        return f"{self.AUTH_ENDPOINT}?{urlencode(params)}"

    async def exchange_code(self, code: str) -> dict[str, Any]:
        if not code or len(code) > 4096:
            raise GmailClientError("oauth_code_invalid")
        return await self._post_token({
            "code": code,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "redirect_uri": self.redirect_uri,
            "grant_type": "authorization_code",
        }, operation="oauth_code_exchange")

    async def refresh_access_token(self, refresh_token: str) -> dict[str, Any]:
        if not refresh_token:
            raise GmailClientError("refresh_token_missing")
        return await self._post_token({
            "refresh_token": refresh_token,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "grant_type": "refresh_token",
        }, operation="oauth_token_refresh")

    async def _post_token(
        self, data: Mapping[str, str], *, operation: str = "oauth_token_exchange"
    ) -> dict[str, Any]:
        try:
            response = await self._http.post(self.TOKEN_ENDPOINT, data=dict(data))
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPStatusError as exc:
            # OAuth token endpoint error codes are machine-readable and safe to
            # log from a strict allowlist. Never log error_description or body.
            oauth_error = None
            try:
                error_payload = exc.response.json()
                raw_error = error_payload.get("error") if isinstance(error_payload, dict) else None
                allowed_errors = {
                    "invalid_request", "invalid_client", "invalid_grant",
                    "unauthorized_client", "unsupported_grant_type",
                    "invalid_scope", "access_denied", "temporarily_unavailable",
                    "server_error",
                }
                if isinstance(raw_error, str) and raw_error in allowed_errors:
                    oauth_error = raw_error
            except (ValueError, TypeError):
                pass
            extra = {
                "email_triage_operation": operation,
                "email_triage_error_type": type(exc).__name__,
                "email_triage_http_status": exc.response.status_code,
            }
            if oauth_error:
                extra["email_triage_oauth_error"] = oauth_error
            logger.error("personal_gmail_google_request_failed", extra=extra)
            raise GmailClientError("google_token_exchange_failed") from None
        except (httpx.HTTPError, ValueError) as exc:
            logger.error(
                "personal_gmail_google_request_failed",
                extra={
                    "email_triage_operation": operation,
                    "email_triage_error_type": type(exc).__name__,
                },
            )
            raise GmailClientError("google_token_exchange_failed") from None
        if not isinstance(payload, dict) or not payload.get("access_token"):
            raise GmailClientError("google_token_response_invalid")
        return payload

    async def user_info(self, access_token: str) -> dict[str, Any]:
        payload = await self._get_json(
            self.USERINFO_ENDPOINT, access_token=access_token, operation="userinfo"
        )
        if not payload.get("sub") or not payload.get("email") or payload.get("email_verified") is not True:
            raise GmailClientError("google_account_identity_unverified")
        return payload

    async def list_unread(self, access_token: str, *, max_results: int = 20) -> list[dict[str, Any]]:
        limit = max(1, min(int(max_results), 20))
        payload = await self._get_json(
            f"{self.GMAIL_API}/users/me/messages",
            access_token=access_token,
            params={"q": "is:unread in:inbox", "maxResults": limit},
            operation="list_unread",
        )
        messages = payload.get("messages") or []
        return [item for item in messages if isinstance(item, dict) and item.get("id")][:limit]

    async def list_cleanup_candidates(
        self, access_token: str, *, max_results: int = 10, page_token: str | None = None
    ) -> dict[str, Any]:
        limit = max(1, min(int(max_results), 20))
        params: dict[str, Any] = {
            "q": "in:inbox -in:spam -in:trash",
            "maxResults": limit,
        }
        if page_token:
            params["pageToken"] = page_token
        payload = await self._get_json(
            f"{self.GMAIL_API}/users/me/messages",
            access_token=access_token,
            params=params,
            operation="list_cleanup_candidates",
        )
        messages = payload.get("messages") or []
        return {
            "messages": [
                item for item in messages
                if isinstance(item, dict) and item.get("id")
            ][:limit],
            "next_page_token": str(payload.get("nextPageToken") or "") or None,
        }

    async def trash_message(self, access_token: str, message_id: str) -> dict[str, Any]:
        if not message_id or len(message_id) > 256:
            raise GmailClientError("gmail_message_id_invalid")
        return await self._post_json(
            f"{self.GMAIL_API}/users/me/messages/{message_id}/trash",
            access_token=access_token,
        )

    async def untrash_message(self, access_token: str, message_id: str) -> dict[str, Any]:
        if not message_id or len(message_id) > 256:
            raise GmailClientError("gmail_message_id_invalid")
        return await self._post_json(
            f"{self.GMAIL_API}/users/me/messages/{message_id}/untrash",
            access_token=access_token,
        )

    async def get_message(self, access_token: str, message_id: str) -> dict[str, Any]:
        if not message_id or len(message_id) > 256:
            raise GmailClientError("gmail_message_id_invalid")
        return await self._get_json(
            f"{self.GMAIL_API}/users/me/messages/{message_id}",
            access_token=access_token,
            params={"format": "full"},
            operation="get_message",
        )

    async def _get_json(
        self,
        url: str,
        *,
        access_token: str,
        params: Mapping[str, Any] | None = None,
        operation: str = "google_api",
    ) -> dict[str, Any]:
        if not access_token:
            raise GmailClientError("google_access_token_missing")
        try:
            response = await self._http.get(
                url,
                params=dict(params or {}),
                headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
            )
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPStatusError as exc:
            # Google error payloads can identify API-not-enabled vs scope/permission
            # failures. Record only bounded machine-readable reason codes; never
            # log response messages, tokens, addresses, or message content.
            google_error_status = None
            google_error_reason = None
            try:
                error_payload = exc.response.json()
                error_data = error_payload.get("error", {}) if isinstance(error_payload, dict) else {}
                if isinstance(error_data, dict):
                    raw_status = error_data.get("status")
                    if isinstance(raw_status, str) and raw_status.replace("_", "").isalnum():
                        google_error_status = raw_status[:64]
                    errors = error_data.get("errors", [])
                    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
                        raw_reason = errors[0].get("reason")
                        if isinstance(raw_reason, str) and raw_reason.replace("_", "").isalnum():
                            google_error_reason = raw_reason[:64]
            except (ValueError, TypeError):
                pass
            extra = {
                "email_triage_operation": operation,
                "email_triage_error_type": type(exc).__name__,
                "email_triage_http_status": exc.response.status_code,
            }
            if google_error_status:
                extra["email_triage_google_error_status"] = google_error_status
            if google_error_reason:
                extra["email_triage_google_error_reason"] = google_error_reason
            logger.error("personal_gmail_google_request_failed", extra=extra)
            raise GmailClientError("google_api_request_failed") from None
        except (httpx.HTTPError, ValueError) as exc:
            logger.error(
                "personal_gmail_google_request_failed",
                extra={
                    "email_triage_operation": operation,
                    "email_triage_error_type": type(exc).__name__,
                },
            )
            raise GmailClientError("google_api_request_failed") from None
        if not isinstance(payload, dict):
            raise GmailClientError("google_api_response_invalid")
        return payload

    async def _post_json(self, url: str, *, access_token: str) -> dict[str, Any]:
        if not access_token:
            raise GmailClientError("google_access_token_missing")
        try:
            response = await self._http.post(
                url, headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"}
            )
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError):
            raise GmailClientError("google_api_request_failed") from None
        if not isinstance(payload, dict):
            raise GmailClientError("google_api_response_invalid")
        return payload

    @staticmethod
    def _decode_header_value(value: str) -> str:
        try:
            return str(make_header(decode_header(value or "")))[:500]
        except (LookupError, TypeError, ValueError):
            return str(value or "")[:500]

    @staticmethod
    def _decode_part(data: str) -> str:
        try:
            padded = data + ("=" * (-len(data) % 4))
            raw = base64.urlsafe_b64decode(padded.encode("ascii"))
            return raw.decode("utf-8", errors="replace")
        except (ValueError, UnicodeError):
            return ""

    @classmethod
    def _collect_text_parts(cls, payload: Mapping[str, Any]) -> tuple[str, str]:
        plain: list[str] = []
        html_parts: list[str] = []
        stack: list[Mapping[str, Any]] = [payload]
        while stack:
            part = stack.pop()
            mime = str(part.get("mimeType") or "").lower()
            body = part.get("body") or {}
            data = body.get("data") if isinstance(body, dict) else None
            if data and mime in {"text/plain", "text/html"}:
                decoded = cls._decode_part(str(data))
                if mime == "text/plain":
                    plain.append(decoded)
                else:
                    html_parts.append(decoded)
            children = part.get("parts") or []
            if isinstance(children, list):
                stack.extend(child for child in children if isinstance(child, dict))
        return "\n".join(plain), "\n".join(html_parts)

    @staticmethod
    def _html_to_text(value: str) -> str:
        without_blocks = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", value or "")
        without_tags = re.sub(r"(?s)<[^>]+>", " ", without_blocks)
        return html.unescape(re.sub(r"\s+", " ", without_tags)).strip()

    @classmethod
    def parse_message(cls, message: Mapping[str, Any], *, max_body_chars: int = 12000) -> dict[str, Any]:
        payload = message.get("payload") or {}
        headers = payload.get("headers") or []
        values: dict[str, str] = {}
        for item in headers:
            if isinstance(item, dict):
                name = str(item.get("name") or "").lower()
                if name in {"from", "subject", "date"} and name not in values:
                    values[name] = cls._decode_header_value(str(item.get("value") or ""))
        plain, html_body = cls._collect_text_parts(payload if isinstance(payload, dict) else {})
        body = plain.strip() or cls._html_to_text(html_body)
        body = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", " ", body)
        return {
            "message_id": str(message.get("id") or "")[:256],
            "thread_id": str(message.get("threadId") or "")[:256],
            "sender": values.get("from", "")[:500],
            "subject": values.get("subject", "(no subject)")[:500],
            "date": values.get("date", "")[:120],
            "body": body[:max_body_chars],
            "body_truncated": len(body) > max_body_chars,
            "label_ids": [str(item) for item in (message.get("labelIds") or []) if str(item)],
            "internal_date_ms": str(message.get("internalDate") or ""),
        }
