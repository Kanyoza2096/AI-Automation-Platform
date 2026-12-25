"""Sentry event/breadcrumb scrubbing and option lockdown.

The Sentry SDK is exercised only for its option surface; the scrubbing functions
are pure and are what actually decide what leaves the process.

Two properties are load-bearing and are tested hard here:

* no raw request path ever leaves the process — only a router-declared template,
  and nothing at all when no template was resolved;
* stacktrace frames are code-only — no locals, no source context.
"""

from __future__ import annotations

import pytest

from starlette.routing import Route

from services.telemetry.config import TelemetryConfig
from services.telemetry.propagation import (
    bind_route_template,
    current_route_template,
    set_route_template,
)
from services.telemetry.sentry import (
    _safe_frame_path,
    _sanitize_stacktrace,
    build_sentry_options,
    capture_exception,
    install_sentry,
    sanitize_breadcrumb,
    sanitize_event,
)

# Identifiers that appear in this platform's real paths and must never ship.
SENSITIVE_PATH_IDS = (
    "msn_01HZX9K4T7Q2V8N5R3B6C1D0EF",  # mission id
    "task_7f3a9c21-4b8e-4f2a-9d10-1a2b3c4d5e6f",  # task id
    "ws_9d8c7b6a5f4e3d2c1b0a",  # workspace id
    "eml_1729384756_abc123def456",  # email record id
    "usr_5T6Y7U8I9O0P",  # user id
)


def _fake_route(path):
    """Duck-typed router stand-in, for paths Starlette itself would reject."""
    from types import SimpleNamespace

    return SimpleNamespace(path=path, matches=lambda scope: None)


def _route(path: str) -> Route:
    """A real router object, which is the only accepted template source."""

    async def _endpoint(request):  # pragma: no cover - never called
        return None

    return Route(path, endpoint=_endpoint)


@pytest.fixture
def route_template():
    """Resolve a route template exactly as the middleware does."""

    def _bind(template: str):
        holder = bind_route_template()
        if template:
            set_route_template(holder, _route(template))
        return holder

    yield _bind
    bind_route_template()  # clear the contextvar for the next test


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


# ── request URL: template or nothing ──────────────────────────────────────


@pytest.mark.parametrize("record_id", SENSITIVE_PATH_IDS)
def test_raw_path_segments_are_never_exported(record_id):
    """The reviewer's finding: the path carried record ids. It must not."""
    event = {
        "request": {
            "method": "POST",
            "url": f"https://app.example.com/api/v1/missions/{record_id}/tasks/{record_id}?expand=1",
            "query_string": "expand=1",
        }
    }
    clean = sanitize_event(event)

    # No template was resolved, so there is no url field at all.
    assert clean["request"] == {"method": "POST"}
    rendered = str(clean)
    assert record_id not in rendered
    assert "/api/v1/missions" not in rendered


def test_request_carries_only_the_route_template(route_template):
    route_template("/api/v1/missions/{mission_id}/tasks")
    event = {
        "request": {
            "method": "POST",
            "url": "https://app.example.com/api/v1/missions/msn_secret123/tasks?expand=1",
        }
    }
    clean = sanitize_event(event)

    assert clean["request"] == {
        "method": "POST",
        "url": "/api/v1/missions/{mission_id}/tasks",
    }
    assert "msn_secret123" not in str(clean)


def test_request_is_omitted_when_there_is_nothing_safe_to_say():
    assert "request" not in sanitize_event({"request": {"url": "https://x/y/msn_1"}})


def test_transaction_ignores_a_raw_path_from_the_sdk(route_template):
    route_template("")
    event = {"transaction": "/api/v1/missions/msn_01HZX9K4T7Q2V8N5R3B6C1D0EF"}
    clean = sanitize_event(event)
    assert "transaction" not in clean
    assert "msn_01HZX9K4T7Q2V8N5R3B6C1D0EF" not in str(clean)


def test_transaction_uses_the_trusted_template(route_template):
    route_template("/api/v1/missions/{mission_id}")
    clean = sanitize_event({"transaction": "/api/v1/missions/msn_secret"})
    assert clean["transaction"] == "/api/v1/missions/{mission_id}"


@pytest.mark.parametrize(
    "raw_path",
    [
        "/api/v1/missions/msn_01HZX9K4T7Q2V8N5R3B6C1D0EF",
        "/api/v1/workspaces/ws_9d8c7b6a5f4e3d2c1b0a/tasks/task_1",
        "/api/v1/email-triage/messages/eml_1729384756_abc123def456",
    ],
)
def test_a_raw_path_string_can_never_become_a_template(raw_path):
    """Provenance, not pattern matching: a path is a str, a route is a Route.

    A raw path and a declared static route are textually indistinguishable, so
    the guarantee has to be "where did this value come from", and this asserts
    the only entry point refuses a string.
    """
    holder = bind_route_template()
    set_route_template(holder, raw_path)  # the mistake a future caller could make
    assert current_route_template() == ""

    clean = sanitize_event(
        {
            "request": {"method": "GET", "url": f"https://app.example.com{raw_path}"},
            "transaction": raw_path,
        }
    )
    assert "url" not in clean.get("request", {})
    assert "transaction" not in clean
    assert raw_path.split("/")[-1] not in str(clean)


@pytest.mark.parametrize(
    "hostile",
    [
        "/api/v1/missions/{mission_id}?token=abc",  # query string
        "https://host/api/v1/{x}",  # absolute URL
        "/api/v1/x/{id}#frag",  # fragment
        "/" + "a" * 200,  # over-long
        "",
    ],
)
def test_structurally_invalid_templates_are_refused(hostile):
    """Shape net: even a genuine route object is refused if it cannot be a path."""
    holder = bind_route_template()
    set_route_template(holder, _fake_route(hostile))
    assert current_route_template() == ""

    clean = sanitize_event({"request": {"method": "GET", "url": "https://h/x"}})
    assert "url" not in clean.get("request", {})


def test_non_route_objects_are_refused():
    """No router object, no template: a 404 or an early failure exports no path."""
    holder = bind_route_template()
    for candidate in (None, 404, object(), {"path": "/api/v1/missions/{id}"}):
        set_route_template(holder, candidate)
        assert current_route_template() == ""


# ── stacktrace: code-only, no locals, no source ───────────────────────────


def _frame_with_everything():
    return {
        "filename": "/home/deploy/app/services/director/orchestration/runtime.py",
        "abs_path": "/home/deploy/app/services/director/orchestration/runtime.py",
        "module": "services.director.orchestration.runtime",
        "function": "execute_agent",
        "lineno": 1234,
        "colno": 7,
        "in_app": True,
        "package": "app",
        "symbol": "execute_agent",
        "raw_function": "execute_agent(mission=<Mission secret>)",
        # The payload channels:
        "vars": {
            "prompt": "Write a sermon about tithing",
            "api_key": "sk-live-abcdef123456",
            "record": {"email_body": "private"},
        },
        "context_line": "    resp = await provider.complete(prompt=prompt)",
        "pre_context": ["# tenant config", "workspace_id = 'ws_9d8c7b6a5f4e3d2c1b0a'"],
        "post_context": ["# after"],
        "source": "line one\nline two",
    }


def test_stacktrace_frames_are_code_only():
    stacktrace = {"frames": [_frame_with_everything()], "regs": {"rsp": "0xdeadbeef"}}
    clean = _sanitize_stacktrace(stacktrace)

    frame = clean["frames"][0]
    assert frame == {
        "filename": "orchestration/runtime.py",
        "module": "services.director.orchestration.runtime",
        "function": "execute_agent",
        "lineno": 1234,
        "colno": 7,
        "in_app": True,
    }
    rendered = str(clean)
    for leaked in (
        "sermon",
        "sk-live-abcdef123456",
        "email_body",
        "provider.complete",
        "workspace_id",
        "line one",
        "rsp",
        "0xdeadbeef",
    ):
        assert leaked not in rendered


def test_stacktrace_through_sanitize_event_cannot_leak_source_or_locals():
    event = {
        "exception": {
            "values": [
                {
                    "type": "RuntimeError",
                    "value": "boom",
                    "stacktrace": {"frames": [_frame_with_everything()]},
                    "mechanism": {"type": "starlette", "handled": False},
                }
            ]
        }
    }
    clean = sanitize_event(event)
    exception = clean["exception"]["values"][0]

    assert set(exception) == {"type", "value", "stacktrace", "mechanism"}
    assert set(exception["stacktrace"]) == {"frames"}
    for forbidden in ("vars", "context_line", "pre_context", "post_context", "source"):
        assert forbidden not in str(exception["stacktrace"])
    assert exception["mechanism"] == {"type": "starlette", "handled": False}


def test_frame_path_drops_home_directory_and_user_name():
    assert _safe_frame_path({"filename": "/home/deploy/app/main.py"}) == "app/main.py"
    assert (
        _safe_frame_path({"abs_path": "C:\\\\Users\\\\alice\\\\app\\\\api\\\\v1.py"})
        == "api/v1.py"
    )
    assert _safe_frame_path({}) == ""


def test_frame_path_falls_back_to_abs_path_and_is_bounded():
    assert _safe_frame_path({"abs_path": "/srv/x/y.py"}) == "x/y.py"
    assert len(_safe_frame_path({"filename": "/" + "d/" * 300 + "f.py"})) <= 120


def test_stacktrace_is_bounded_in_frames_and_absent_when_unusable():
    frames = [{"filename": f"/a/b/f{i}.py"} for i in range(200)]
    assert len(_sanitize_stacktrace({"frames": frames})["frames"]) == 50
    assert _sanitize_stacktrace({"frames": []}) is None
    assert _sanitize_stacktrace({}) is None
    assert _sanitize_stacktrace(None) is None
    assert _sanitize_stacktrace({"frames": "nope"}) is None


# ── other fields ─────────────────────────────────────────────────────────


def test_request_is_reduced_to_method_and_no_body_headers_or_cookies():
    event = {
        "event_id": "abc",
        "request": {
            "method": "POST",
            "url": "https://app.example.com/api/v1/email-triage/oauth/callback?code=SECRET_CODE",
            "query_string": "code=SECRET_CODE&state=xyz",
            "data": {"password": "hunter2", "body": "Here is the sermon draft"},
            "cookies": {"session": "abcdef"},
            "headers": {"Authorization": "Bearer sk-live-123456"},
            "env": {"REMOTE_ADDR": "203.0.113.9"},
        },
        "user": {"email": "person@example.com", "ip_address": "203.0.113.9"},
    }
    clean = sanitize_event(event)

    assert clean["request"] == {"method": "POST"}
    assert "user" not in clean
    rendered = str(clean)
    for leaked in (
        "SECRET_CODE",
        "hunter2",
        "sermon draft",
        "abcdef",
        "sk-live-123456",
        "203.0.113.9",
        "person@example.com",
    ):
        assert leaked not in rendered


def test_exception_value_is_scrubbed_but_type_is_kept():
    event = {
        "exception": {
            "values": [
                {
                    "type": "HTTPStatusError",
                    "value": "401 for POST https://api.provider.com with Authorization: Bearer sk-abcdef123456 contact ops@example.com",
                }
            ]
        }
    }
    clean = sanitize_event(event)
    value = clean["exception"]["values"][0]["value"]
    assert clean["exception"]["values"][0]["type"] == "HTTPStatusError"
    assert "sk-abcdef123456" not in value
    assert "ops@example.com" not in value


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


def test_breadcrumbs_are_bounded_and_path_categories_are_dropped():
    event = {
        "breadcrumbs": {
            "values": [
                {
                    "category": "httpx",
                    "message": "POST https://provider/complete body=prompt",
                    "data": {"body": "x"},
                },
                {"category": "exception", "message": "ValueError raised", "level": "error"},
                {
                    "category": "navigation",
                    "message": "opened /missions/msn_01HZX9K4T7Q2V8N5R3B6C1D0EF",
                },
                {
                    "category": "sentry.event",
                    "message": "event processed",
                    "data": {"status_code": 500, "url": "/x/y"},
                },
            ]
        }
    }
    clean = sanitize_event(event)
    values = clean["breadcrumbs"]["values"]
    assert [crumb["category"] for crumb in values] == ["exception", "sentry.event"]
    # Path/URL data keys are dropped; codes survive.
    assert values[1]["data"] == {"status_code": 500}
    assert "msn_01HZX9K4T7Q2V8N5R3B6C1D0EF" not in str(clean)


def test_breadcrumb_with_sensitive_message_is_scrubbed():
    crumb = {"category": "exception", "message": "login failed password=hunter2 for a@b.co"}
    clean = sanitize_breadcrumb(crumb)
    assert "hunter2" not in clean["message"]
    assert "a@b.co" not in clean["message"]


def test_breadcrumb_data_keeps_codes_only():
    crumb = {
        "category": "sentry.event",
        "data": {
            "status_code": 502,
            "method": "GET",
            "to": "/missions/msn_1",
            "nested": {"body": "payload"},
        },
    }
    clean = sanitize_breadcrumb(crumb)
    assert clean["data"] == {"status_code": 502}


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
