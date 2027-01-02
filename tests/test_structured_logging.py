"""The structured log line: redacted, bounded, attributable, honest.

Nothing here tests that logging works - logging always works. It tests the four
ways a log line becomes a liability: it leaks a secret, it carries an unbounded
blob, it cannot be tied to a mission, or it invents a reason code nobody can act
on.
"""
from __future__ import annotations

import json
import logging
from typing import Any, cast

import pytest

from core.redaction import REDACTED
from core.structured_logging import (
    MAX_FIELDS,
    REASON_CODES,
    SCHEMA,
    log_event,
    reason_known,
    register_reason_code,
)
from services.director.observability import TraceContext


@pytest.fixture()
def logger():
    return logging.getLogger("kdo.test.structured")


@pytest.fixture()
def trace():
    return TraceContext(
        trace_id="tr-1",
        correlation_id="cor-1",
        workspace_id="ws-1",
        mission_id="ms-1",
        task_id="tk-1",
    )


# --- envelope ---------------------------------------------------------------


def test_emits_one_json_object_on_the_logger(logger, caplog):
    caplog.set_level(logging.INFO, logger="kdo.test.structured")
    log_event(logger, "mission.dispatch.started")

    assert len(caplog.records) == 1
    assert json.loads(caplog.records[0].getMessage())["event"] == "mission.dispatch.started"


def test_returns_the_record_it_emitted(logger, caplog):
    caplog.set_level(logging.INFO, logger="kdo.test.structured")
    returned = log_event(logger, "mission.dispatch.started", outcome="accepted")

    emitted = json.loads(caplog.records[0].getMessage())
    assert returned == emitted
    assert returned["schema"] == SCHEMA


def test_level_is_honoured(logger, caplog):
    caplog.set_level(logging.DEBUG, logger="kdo.test.structured")
    log_event(logger, "mission.dispatch.failed", level="error")
    assert caplog.records[0].levelno == logging.ERROR


@pytest.mark.parametrize("bad", ["Mission.Dispatch", "nodot", "", "mission..x", "mission.-x"])
def test_an_unstructured_event_name_is_rejected(logger, bad):
    with pytest.raises(ValueError):
        log_event(logger, bad)


def test_an_unknown_level_is_rejected(logger):
    with pytest.raises(ValueError):
        log_event(logger, "mission.dispatch.started", level="shout")


# --- attribution ------------------------------------------------------------


def test_trace_scope_is_carried_onto_the_line(logger, caplog, trace):
    caplog.set_level(logging.INFO, logger="kdo.test.structured")
    record = log_event(logger, "mission.task.started", trace=trace)

    assert record["trace_id"] == "tr-1"
    assert record["correlation_id"] == "cor-1"
    assert record["workspace_id"] == "ws-1"
    assert record["mission_id"] == "ms-1"
    assert record["task_id"] == "tk-1"


def test_a_non_trace_object_is_rejected(logger):
    with pytest.raises(TypeError):
        log_event(logger, "mission.dispatch.started", trace=cast(Any, {"trace_id": "x"}))


# --- redaction --------------------------------------------------------------


@pytest.mark.parametrize(
    "key", ["api_token", "Authorization", "db_password", "client_secret", "private_key"]
)
def test_a_sensitive_field_never_reaches_the_log(logger, caplog, key):
    caplog.set_level(logging.INFO, logger="kdo.test.structured")
    record = log_event(logger, "integration.call.started", **cast(dict[str, Any], {key: "s3cr3t-value"}))

    assert record["fields"][key] == REDACTED
    assert "s3cr3t-value" not in caplog.records[0].getMessage()


def test_nested_sensitive_fields_are_redacted(logger):
    record = log_event(
        logger, "integration.call.started", nested={"password": "hunter2", "region": "eu"}
    )

    assert record["fields"]["nested"]["password"] == REDACTED
    assert record["fields"]["nested"]["region"] == "eu"


def test_error_text_is_redacted_not_just_the_field_name(logger):
    error = Exception("auth failed with sk-live-abcdef for ops@example.com at /srv/secret")
    record = log_event(logger, "integration.call.failed", error=error)

    assert "sk-live-abcdef" not in record["error"]
    assert "ops@example.com" not in record["error"]


def test_redaction_does_not_leak_through_json_serialisation(logger, caplog):
    caplog.set_level(logging.INFO, logger="kdo.test.structured")
    log_event(logger, "integration.call.started", api_key="leak-me-please")

    assert "leak-me-please" not in caplog.text


# --- bounds -----------------------------------------------------------------


def test_extra_fields_are_bounded_and_the_record_says_so(logger):
    fields = {f"field_{index}": index for index in range(MAX_FIELDS + 5)}
    record = log_event(logger, "mission.dispatch.started", **cast(dict[str, Any], fields))

    assert len(record["fields"]) == MAX_FIELDS
    assert record["fields_truncated"] is True


def test_within_the_bound_nothing_is_marked_truncated(logger):
    record = log_event(logger, "mission.dispatch.started", a=1, b=2)
    assert record["fields_truncated"] is False


def test_a_large_string_value_is_capped(logger):
    record = log_event(logger, "mission.dispatch.started", blob="x" * 50_000)
    assert len(record["fields"]["blob"]) == 2_000


# --- reason-code vocabulary -------------------------------------------------


def test_a_registered_reason_code_is_marked_known(logger):
    record = log_event(
        logger, "mission.dispatch.blocked", reason_code="mission_stalled"
    )
    assert record["reason_known"] is True
    assert record["reason_category"] == "dispatch"


def test_an_unregistered_code_is_recorded_not_invented(logger):
    record = log_event(logger, "mission.dispatch.blocked", reason_code="made_up_code")

    assert record["reason_known"] is False
    assert record["reason_category"] is None
    assert "made_up_code" in REASON_CODES or record["reason_code"] == "made_up_code"


def test_an_unknown_code_never_raises(logger):
    """The caller is already on a failure path; losing the line is worse."""
    assert log_event(logger, "mission.dispatch.blocked", reason_code="unknown") is not None


def test_registering_a_code_makes_it_known(logger):
    register_reason_code("test_only_code", "test")
    assert reason_known("test_only_code") is True
    assert log_event(logger, "mission.dispatch.blocked", reason_code="test_only_code")[
        "reason_category"
    ] == "test"


def test_registering_the_same_code_twice_is_idempotent():
    register_reason_code("test_idempotent", "test")
    register_reason_code("test_idempotent", "test")
    assert REASON_CODES["test_idempotent"] == "test"


def test_reregistering_under_a_different_category_is_rejected():
    register_reason_code("test_conflict", "dispatch")
    with pytest.raises(ValueError):
        register_reason_code("test_conflict", "publishing")


@pytest.mark.parametrize("bad", ["", "   ", None])
def test_an_empty_code_cannot_be_registered(bad):
    with pytest.raises(ValueError):
        register_reason_code(bad, "dispatch")


# --- single source of truth -------------------------------------------------


def test_the_sensitive_key_list_has_exactly_one_definition():
    """Guards the merge that moved it out of observability.

    A second copy of this list is a security bug, not a style problem: whichever
    copy is stale silently stops redacting a real secret name. Identity, not
    equality - there must be one object.
    """
    from core import redaction
    from services.director import observability

    assert observability.SENSITIVE_KEY_PARTS is redaction.SENSITIVE_KEY_PARTS
    assert observability.REDACTED is redaction.REDACTED


def test_every_sensitive_part_actually_redacts():
    from core.redaction import SENSITIVE_KEY_PARTS, redact

    for part in SENSITIVE_KEY_PARTS:
        assert redact({f"my_{part}_value": "x"}) == {f"my_{part}_value": REDACTED}


def test_observability_and_core_redact_identically():
    from core import redaction
    from services.director import observability

    payload = {"api_token": "a", "nested": {"session_key": "b", "keep": 1}, "list": [{"credential": "c"}]}
    assert observability.redact(payload) == redaction.redact(payload)


def test_the_emitter_does_not_need_the_director_package(logger, monkeypatch):
    """The emitter must stay importable where FastAPI is not installed.

    A worker, a migration script or the CLI has no business pulling the Director
    package - and therefore FastAPI - just to write a redacted log line. This
    pins the dependency direction.
    """
    import builtins

    from core import structured_logging

    source = __import__("inspect").getsource(structured_logging)
    assert "from services." not in source, (
        "core/structured_logging.py must not import from services/; that reverses "
        "the dependency and drags FastAPI into every script"
    )
    assert builtins is not None
