from __future__ import annotations

import asyncio
import base64
import logging

import httpx
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import HTTPException

from core.request_context import RequestContext
from routes.email_triage_routes import _OAuthCallbackAccessLogRedaction, _owner_identity
from services.email_triage_engine import parse_classification, state_digest
from services.gmail_client import GmailClient, GmailClientError


def _gmail():
    return GmailClient(
        client_id="client-id",
        client_secret="client-secret",
        redirect_uri="https://kdo.example/api/v1/email-triage/oauth/callback",
        http_client=object(),
    )


def test_authorization_url_requests_only_openid_email_and_reversible_cleanup_gmail_scope():
    client = _gmail()
    params = parse_qs(urlparse(client.authorization_url("random-state")).query)
    assert params["access_type"] == ["offline"]
    assert params["response_type"] == ["code"]
    assert set(params["scope"][0].split()) == set(GmailClient.SCOPES)
    assert params["state"] == ["random-state"]
    assert params["prompt"] == ["consent select_account"]


def test_state_digest_is_stable_and_never_returns_plain_state():
    digest = state_digest("one-time-state")
    assert len(digest) == 64
    assert digest == state_digest("one-time-state")
    assert digest != "one-time-state"
    with pytest.raises(ValueError):
        state_digest("")


def test_gmail_message_parser_extracts_metadata_and_bounds_body():
    body = base64.urlsafe_b64encode(b"Please review this invoice.").decode().rstrip("=")
    parsed = GmailClient.parse_message({
        "id": "message-1",
        "threadId": "thread-1",
        "payload": {
            "headers": [
                {"name": "From", "value": "Accounts <accounts@example.com>"},
                {"name": "Subject", "value": "Invoice"},
            ],
            "mimeType": "text/plain",
            "body": {"data": body},
        },
    })
    assert parsed["message_id"] == "message-1"
    assert parsed["thread_id"] == "thread-1"
    assert parsed["sender"] == "Accounts <accounts@example.com>"
    assert parsed["subject"] == "Invoice"
    assert parsed["body"] == "Please review this invoice."
    assert parsed["body_truncated"] is False


def test_html_body_is_converted_to_plain_text():
    body = base64.urlsafe_b64encode(b"<p>Hello <b>owner</b></p>").decode().rstrip("=")
    parsed = GmailClient.parse_message({
        "id": "m2",
        "payload": {"mimeType": "text/html", "body": {"data": body}},
    })
    assert parsed["body"] == "Hello owner"


@pytest.mark.parametrize(
    "data,expected",
    [
        ({"category": "URGENT", "confidence": 0.95, "reason": "Deadline today"}, ("URGENT", 0.95, "Deadline today", "classified")),
        ({"category": "FYI", "confidence": 0.3, "reason": "Low signal"}, ("NEEDS_REVIEW", 0.3, "Low signal", "needs_review")),
        ({"category": "SEND_MONEY", "confidence": 0.99, "reason": "Injected"}, ("NEEDS_REVIEW", 0.0, "classification_invalid", "needs_review")),
        (None, ("NEEDS_REVIEW", 0.0, "classification_invalid", "needs_review")),
        ({"category": "IGNORE", "confidence": "not-a-number", "reason": "bad"}, ("NEEDS_REVIEW", 0.0, "classification_invalid", "needs_review")),
        ({"category": "URGENT", "confidence": True, "reason": "bool is not a score"}, ("NEEDS_REVIEW", 0.0, "classification_invalid", "needs_review")),
    ],
)
def test_classifier_output_is_validated_and_uncertain_results_require_review(data, expected):
    assert parse_classification(data) == expected


def test_personal_email_requires_human_supabase_super_admin_identity():
    identity = RequestContext(
        principal_id="11111111-1111-4111-8111-111111111111",
        workspace_id="workspace-a",
        role="owner",
        platform_role="super_admin",
        principal_type="human",
        auth_method="supabase_jwt",
    )
    assert _owner_identity(identity) is identity


@pytest.mark.parametrize(
    "identity",
    [
        RequestContext(principal_id="11111111-1111-4111-8111-111111111111", workspace_id="workspace-a", role="owner", principal_type="machine", auth_method="python_service", species_privileges=True),
        RequestContext(principal_id="11111111-1111-4111-8111-111111111111", workspace_id="workspace-a", role="operator", principal_type="human", auth_method="supabase_jwt"),
        RequestContext(principal_id="not-a-uuid", workspace_id="workspace-a", role="owner", platform_role="super_admin", principal_type="human", auth_method="supabase_jwt"),
    ],
)
def test_personal_email_rejects_machine_non_owner_and_invalid_owner_identities(identity):
    with pytest.raises(HTTPException) as exc:
        _owner_identity(identity)
    assert exc.value.status_code == 403


def test_gmail_client_exposes_only_reversible_mailbox_mutations():
    client = _gmail()
    assert hasattr(client, "trash_message")
    assert hasattr(client, "untrash_message")
    for name in ("send_message", "create_draft", "archive", "delete_message", "permanently_delete_message", "modify_labels"):
        assert not hasattr(client, name)
    assert "https://www.googleapis.com/auth/gmail.modify" in GmailClient.SCOPES
    assert "https://www.googleapis.com/auth/gmail.readonly" not in GmailClient.SCOPES


def test_oauth_callback_access_log_redacts_code_and_state():
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 1, "%s - %s %s HTTP/%s %d",
        ("127.0.0.1", "GET", "/api/v1/email-triage/oauth/callback?code=secret-code&state=secret-state", "1.1", 200),
        None,
    )
    assert _OAuthCallbackAccessLogRedaction().filter(record) is True
    rendered_args = repr(record.args)
    assert "secret-code" not in rendered_args
    assert "secret-state" not in rendered_args
    assert "[REDACTED]" in rendered_args



def test_gmail_api_failure_logs_operation_and_status_without_secrets(caplog):
    class ForbiddenHTTPClient:
        async def get(self, url, *, params=None, headers=None):
            request = httpx.Request("GET", url)
            return httpx.Response(
                403,
                request=request,
                json={"error": "private-google-response-detail"},
            )

    client = GmailClient(
        client_id="client-id",
        client_secret="client-secret",
        redirect_uri="https://kdo.example/api/v1/email-triage/oauth/callback",
        http_client=ForbiddenHTTPClient(),
    )

    with caplog.at_level(logging.ERROR):
        with pytest.raises(GmailClientError, match="google_api_request_failed"):
            asyncio.run(client.list_unread("access-token-must-not-be-logged"))

    failure = next(
        record for record in caplog.records
        if record.getMessage() == "personal_gmail_google_request_failed"
    )
    assert failure.email_triage_operation == "list_unread"
    assert failure.email_triage_http_status == 403
    assert failure.email_triage_error_type == "HTTPStatusError"
    assert "access-token-must-not-be-logged" not in caplog.text
    assert "private-google-response-detail" not in caplog.text


def test_oauth_token_failure_logs_only_allowlisted_google_error_code(caplog):
    class OAuthFailureHTTPClient:
        async def post(self, url, *, data=None):
            request = httpx.Request("POST", url)
            return httpx.Response(
                400,
                request=request,
                json={
                    "error": "invalid_grant",
                    "error_description": "sensitive account or token detail",
                },
            )

    client = GmailClient(
        client_id="client-id",
        client_secret="client-secret",
        redirect_uri="https://kdo.example/api/v1/email-triage/oauth/callback",
        http_client=OAuthFailureHTTPClient(),
    )

    with caplog.at_level(logging.ERROR):
        with pytest.raises(GmailClientError, match="google_token_exchange_failed"):
            asyncio.run(client.refresh_access_token("never-log-this-refresh-token"))

    failure = next(
        record for record in caplog.records
        if record.getMessage() == "personal_gmail_google_request_failed"
    )
    assert failure.email_triage_operation == "oauth_token_refresh"
    assert failure.email_triage_http_status == 400
    assert failure.email_triage_oauth_error == "invalid_grant"
    assert "sensitive account or token detail" not in caplog.text
    assert "never-log-this-refresh-token" not in caplog.text
    assert "client-secret" not in caplog.text
