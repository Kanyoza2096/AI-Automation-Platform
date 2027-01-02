"""One machine-readable log line per event, composed from the pieces we already have.

What was missing: ``services.director.observability`` owns trace correlation
(``TraceContext``) and structural redaction (``redact``, ``SENSITIVE_KEY_PARTS``),
and ``core.redaction.sanitize_error_message`` owns free-text redaction. Nothing
joined them into the line an operator actually reads, so every call site invented
its own format. This module is the join. It adds no new schema, no new redaction
rule and no second secret list.

Contract:

* exactly one JSON object per call, on the logger at the requested level;
* every value redacted - keys by ``SENSITIVE_KEY_PARTS``, free text by
  ``sanitize_error_message``, containers by ``observability.redact``;
* bounded - at most ``MAX_FIELDS`` extra fields, each value capped by ``redact``;
* attributable - trace, correlation, workspace, mission and task ids whenever a
  ``TraceContext`` is supplied;
* honest about unknown reason codes - ``reason_known: false`` is recorded rather
  than invented, because the caller is already on a failure path and losing the
  log line would be worse than an incomplete vocabulary.

Logging grants no authority: an event is a record that something happened, never
permission to act.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Protocol, runtime_checkable

from core.redaction import (
    REDACTED,
    is_sensitive_key,
    redact,
    sanitize_error_message,
)

SCHEMA = "kdo.log-event.v1"


@runtime_checkable
class TraceLike(Protocol):
    """The shape of ``services.director.observability.TraceContext``.

    Structural, not nominal, so this module never imports the Director package -
    and therefore never drags FastAPI into a worker, a script or the CLI.
    """

    trace_id: str
    correlation_id: str
    workspace_id: str
    mission_id: str
    task_id: str
    actor_id: str
    parent_event_id: str

#: Extra fields beyond this are dropped and the record says so. An unbounded log
#: line is how a payload dump ends up in a log aggregator.
MAX_FIELDS = 24

_EVENT_NAME = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")

_LEVELS = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
    "critical": logging.CRITICAL,
}

#: Reason-code vocabulary. Codes are registered, not guessed: an operator reading
#: ``reason_known: false`` knows the registry, not the platform, is incomplete.
#: Seeded from codes that exist in ``orchestration/dispatch_slo.py``.
REASON_CODES: dict[str, str] = {
    "mission_stalled": "dispatch",
    "missions_blocked": "dispatch",
    "stalled_mission_age_exceeds_stuck_age": "dispatch",
    "blocked_mission_count_blocked_invalid": "dispatch",
}


def register_reason_code(code: str, category: str) -> None:
    """Add a reason code to the vocabulary. Idempotent for the same category."""
    name = str(code or "").strip()
    group = str(category or "").strip()
    if not name:
        raise ValueError("reason code must be a non-empty string")
    if not group:
        raise ValueError("reason code needs a category")
    existing = REASON_CODES.get(name)
    if existing is not None and existing != group:
        raise ValueError(f"reason code {name!r} already registered as {existing!r}")
    REASON_CODES[name] = group


def reason_known(code: str) -> bool:
    return str(code or "").strip() in REASON_CODES


def log_event(
    logger: logging.Logger,
    event: str,
    *,
    trace: TraceLike | None = None,
    outcome: str | None = None,
    reason_code: str | None = None,
    level: str = "info",
    **fields: Any,
) -> dict[str, Any]:
    """Emit one redacted, bounded JSON line and return the record that was emitted.

    Returning the record keeps call sites testable without a log handler.
    """
    if not isinstance(event, str) or not _EVENT_NAME.match(event):
        raise ValueError(
            f"event must be a dotted lowercase name like 'mission.dispatch.blocked', got {event!r}"
        )
    key = str(level).lower()
    if key not in _LEVELS:
        raise ValueError(f"level must be one of {sorted(_LEVELS)}, got {level!r}")
    if trace is not None and not isinstance(trace, TraceLike):
        raise TypeError(
            "trace must provide trace_id, correlation_id and workspace_id "
            f"(a TraceContext does), got {type(trace).__name__}"
        )

    record: dict[str, Any] = {"schema": SCHEMA, "event": event}

    if trace is not None:
        record.update(
            {
                "trace_id": trace.trace_id,
                "correlation_id": trace.correlation_id,
                "workspace_id": trace.workspace_id,
                "mission_id": trace.mission_id,
                "task_id": trace.task_id,
                "actor_id": trace.actor_id,
                "parent_event_id": trace.parent_event_id,
            }
        )

    if outcome is not None:
        record["outcome"] = str(outcome)[:64]

    if reason_code is not None:
        code = str(reason_code).strip()[:128]
        record["reason_code"] = code
        record["reason_known"] = code in REASON_CODES
        record["reason_category"] = REASON_CODES.get(code)

    error = fields.pop("error", None)
    if error is not None:
        record["error"] = sanitize_error_message(error)

    selected = list(fields.items())
    record["fields_truncated"] = len(selected) > MAX_FIELDS
    record["fields"] = {
        str(name)[:64]: (REDACTED if is_sensitive_key(str(name)) else redact(value))
        for name, value in selected[:MAX_FIELDS]
    }

    logger.log(_LEVELS[key], json.dumps(record, default=str, sort_keys=True))
    return record


__all__ = [
    "MAX_FIELDS",
    "TraceLike",
    "REASON_CODES",
    "SCHEMA",
    "log_event",
    "reason_known",
    "register_reason_code",
]
