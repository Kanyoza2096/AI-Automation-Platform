"""Sentry event/breadcrumb scrubbing and option lockdown.

The Sentry SDK is exercised only for its option surface; the scrubbing functions
are pure and are what actually decide what leaves the process.
"""

from __future__ import annotations

import pytest

from services.telemetry.config import TelemetryConfig
from services.telemetry.sentry import (
    _safe_path,
    build_sentry_options,
    capture_exception,
    install_sentry,
    sanitize_breadcrumb,
    sanitize_event,
)


def test_options_lock_down_payload_capture():
    config = TelemetryConfig.from_env({"SENTRY_DSN": "https://key@sentry.example.com/1"})
    options = build_sentry_options(config, dsn="https://key@sentry.example.com/1")

    assert options["send_default_pii"] is False
    assert options["max_request_body_size"] == "never"
    assert options["include_local_variables"] is False
    assert options["attach_stacktrace"] is False
    assert options["traces_sample_rate"] == 0.0
    # No logging/httpx/redis breadcrumb integrations may be auto-enabled.
    assert options["default_integrations"] is False
    assert options["auto_enabling_integrations"] is False
    assert options["max_breadcrumbs"] == 10
    assert options["before_send"] is sanitize_event
    assert options["before_breadcrumb"] is sanitize_breadcrumb


def test_request_is_reduced_to_method_and_path():
    event = {
        "event_id": "abc",
        "request": {
            "method": "POST",
            "url": "https://app.example.com/api/v1/email-triage/oauth/callback?code=SECRET_CODE&state=xyz",
            "query_string": "code=SECRET_CODE&state=xyz",
            "data": {"password": "hunter2", "body": "Here is the sermon draft"},
            "cookies": {"session": "abcdef"},
            "headers": {"Authorization": "Bearer sk-live-123456"},
            "env": {"REMOTE_ADDR": "203.0.113.9"},
        },
        "user": {"email": "person@example.com", "ip_address": "203.0.113.9"},
    }
    clean = sanitize_event(event)

    assert clean["request"] == {
        "method": "POST",
        "url": "/api/v1/email-triage/oauth/callback",
    }
    assert "user" not in clean
    rendered = str(clean)
    for leaked in ("SECRET_CODE", "hunter2", "sermon draft", "abcdef", "sk-live-123456", "203.0.113.9", "person@example.com"):
        assert leaked not in rendered


def test_exception_value_is_scrubbed_but_type_is_kept():
    event = {
        "exception": {
            "values": [
                {
                    "type": "HTTPStatusError",
                    "value": "401 for POST https://api.provider.com with Authorization: Bearer sk-abcdef123456 contact ops@example.com",
                    "stacktrace": {"frames": []},
                    "mechanism": {"type": "starlette", "handled": False},
                }
            ]
        }
    }
    clean = sanitize_event(event)
    value = clean["exception"]["values"][0]["value"]
    assert clean["exception"]["values"][0]["type"] == "HTTPStatusError"
    assert "sk-abcdef123456" not in value
    assert "ops@example.com" not in value
    assert "stacktrace" in clean["exception"]["values"][0]


def test_extra_and_contexts_are_scrubbed_and_filtered():
    event = {
        "extra": {"kb_content": "secret doctrine text", "attempt": 3},
        "contexts": {
            "runtime": {"name": "CPython", "version": "3.13"},
            "tenant": {"workspace_id": "ws_1", "prompt": "write a post"},
        },
        "tags": {"kdo.boundary": "director.dispatch"},
    }
    clean = sanitize_event(event)
    assert "tenant" not in clean["contexts"]
    assert clean["contexts"]["runtime"]["name"] == "CPython"
    assert clean["extra"]["kb_content"] == "[REDACTED]"
    assert clean["extra"]["attempt"] == 3


def test_breadcrumbs_are_bounded_and_category_filtered():
    event = {
        "breadcrumbs": {
            "values": [
                {"category": "httpx", "message": "POST https://provider/complete body=prompt text", "data": {"body": "x"}},
                {"category": "exception", "message": "ValueError raised", "level": "error"},
                {"category": "navigation", "message": "opened /dashboard", "data": {"to": "/dashboard"}},
            ]
        }
    }
    clean = sanitize_event(event)
    categories = [crumb["category"] for crumb in clean["breadcrumbs"]["values"]]
    assert categories == ["exception", "navigation"]
    assert clean["breadcrumbs"]["values"][1]["data"] == {"to": "/dashboard"}


def test_breadcrumb_with_sensitive_message_is_scrubbed():
    crumb = {"category": "exception", "message": "login failed password=hunter2 for a@b.co"}
    clean = sanitize_breadcrumb(crumb)
    assert "hunter2" not in clean["message"]
    assert "a@b.co" not in clean["message"]


def test_breadcrumb_data_keeps_scalars_only():
    crumb = {"category": "navigation", "data": {"to": "/x", "nested": {"body": "payload"}}}
    clean = sanitize_breadcrumb(crumb)
    assert clean["data"] == {"to": "/x"}


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://app.example.com/api/v1/x?token=1", "/api/v1/x"),
        ("/api/v1/x?token=1", "/api/v1/x"),
        ("", ""),
    ],
)
def test_safe_path_drops_scheme_host_and_query(url, expected):
    assert _safe_path(url) == expected


def test_install_refuses_missing_and_non_https_dsn():
    missing = install_sentry(TelemetryConfig.from_env({}), dsn="")
    assert missing.status == "unavailable"
    assert missing.reason == "dsn_missing"

    plain = install_sentry(
        TelemetryConfig.from_env({"SENTRY_DSN": "http://key@sentry.example.com/1"}),
        dsn="http://key@sentry.example.com/1",
    )
    assert plain.status == "unavailable"
    assert plain.reason == "dsn_not_https"


def test_capture_exception_without_init_is_silent():
    capture_exception(RuntimeError("nobody is listening"))
