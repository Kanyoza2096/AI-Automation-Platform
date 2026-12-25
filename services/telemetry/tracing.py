"""Child spans at real business boundaries.

``services.telemetry.otel`` installs the provider and ``middleware`` produces one
server span per HTTP request. This module is the small counterpart used *inside*
the process: a boundary span around a real unit of work (a scheduler dispatch, a
Director wave, one agent execution, one native adapter call, one durable outcome
write).

Rules enforced here, because telemetry must never be able to change behaviour:

* every helper is total — a missing SDK, an uninstalled provider or a broken
  tracer degrades to a plain ``with`` that does nothing;
* exception recording is disabled at the SDK level and replaced by a class-name
  only ``kdo.outcome``/``kdo.reason_code``, so an exception *message* (which can
  embed a DSN, a URL or user content) can never reach an exporter;
* attributes pass through ``sanitize_attributes``, so only allowlisted,
  low-cardinality keys survive.

No span is a claim about correctness. A span records that a boundary was
entered and how it ended; it never marks a task verified or a publish allowed.
"""

from __future__ import annotations

import contextlib
import time
from typing import Any, Iterator, Mapping, Optional

from services.telemetry.sanitize import sanitize_attributes

# Outcomes that mean "this boundary failed". Used only to set the OTel span
# status; the business layer keeps its own, more precise vocabulary.
_ERROR_OUTCOMES = frozenset(
    {"error", "failed", "timeout", "cancelled", "outcome_unknown"}
)


def get_tracer():
    """Return the boundary tracer, or ``None`` when the API is unavailable.

    Module level (rather than a private import) so tests can substitute their
    own in-memory provider's tracer without touching the process-global one.
    """
    try:
        from opentelemetry import trace

        return trace.get_tracer("kdo.boundary")
    except Exception:  # noqa: BLE001
        return None


class SpanHandle:
    """Bounded handle over a span; safe to call when there is no span."""

    __slots__ = ("_span",)

    def __init__(self, span: Any = None) -> None:
        self._span = span

    @property
    def trace_id(self) -> str:
        return self._context_value("trace_id", 32)

    @property
    def span_id(self) -> str:
        return self._context_value("span_id", 16)

    def _context_value(self, name: str, width: int) -> str:
        try:
            context = self._span.get_span_context()
            if not context.is_valid:
                return ""
            return format(getattr(context, name), f"0{width}x")
        except Exception:  # noqa: BLE001
            return ""

    def outcome(
        self,
        outcome: str,
        *,
        reason_code: Optional[str] = None,
        retryable: Optional[bool] = None,
    ) -> None:
        """Record a bounded outcome code. Never raises."""
        if self._span is None:
            return
        try:
            attributes = sanitize_attributes(
                {
                    "kdo.outcome": outcome,
                    "kdo.reason_code": reason_code,
                    "kdo.retryable": retryable,
                }
            )
            if attributes:
                self._span.set_attributes(attributes)
            if outcome in _ERROR_OUTCOMES:
                from opentelemetry.trace import Status, StatusCode

                self._span.set_status(Status(StatusCode.ERROR))
        except Exception:  # noqa: BLE001
            pass

    def outcome_from_exception(self, exc: BaseException) -> None:
        """Classify an exception into a bounded outcome. Never reads the message."""
        import asyncio

        if isinstance(exc, asyncio.CancelledError):
            code = "cancelled"
        elif isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
            code = "timeout"
        else:
            code = "error"
        self.outcome(code, reason_code=type(exc).__name__)

    def set_duration_ms(self, milliseconds: int) -> None:
        if self._span is None:
            return
        try:
            self._span.set_attribute("kdo.duration_ms", int(milliseconds))
        except Exception:  # noqa: BLE001
            pass


def _span_kind():
    try:
        from opentelemetry.trace import SpanKind

        return SpanKind.INTERNAL
    except Exception:  # noqa: BLE001
        return None


def _close_span(span_cm: Any) -> None:
    """Exit the span context manager without ever raising into the caller."""
    try:
        span_cm.__exit__(None, None, None)
    except Exception:  # noqa: BLE001
        pass


@contextlib.contextmanager
def boundary_span(
    name: str,
    *,
    boundary: str = "",
    component: Optional[str] = None,
    attributes: Optional[Mapping[str, Any]] = None,
) -> Iterator[SpanHandle]:
    """Open a child span for the current context. Degrades to a no-op.

    A sync context manager is safe around ``await`` because OpenTelemetry stores
    the active span in a ``ContextVar``: setting it inside one task never leaks
    into a sibling task.
    """
    handle = SpanHandle(None)
    tracer = get_tracer()
    if tracer is None:
        yield handle
        return

    merged: dict[str, Any] = {"kdo.boundary": boundary or None, "kdo.component": component}
    if attributes:
        merged.update(attributes)
    clean = sanitize_attributes(merged)
    try:
        span_cm = tracer.start_as_current_span(
            str(name or "kdo.boundary")[:120],
            kind=_span_kind(),
            attributes=clean,
            record_exception=False,
            set_status_on_exception=False,
        )
    except Exception:  # noqa: BLE001 - a broken tracer must not fail the work
        yield handle
        return

    try:
        span = span_cm.__enter__()
    except Exception:  # noqa: BLE001
        yield handle
        return

    handle._span = span
    started = time.monotonic()
    try:
        yield handle
    except BaseException as exc:  # noqa: BLE001 - classify, then re-raise unchanged
        handle.outcome_from_exception(exc)
        raise
    finally:
        handle.set_duration_ms(int((time.monotonic() - started) * 1000))
        _close_span(span_cm)


__all__ = ["SpanHandle", "boundary_span", "get_tracer"]
