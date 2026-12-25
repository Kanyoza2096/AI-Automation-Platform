"""Optional Sentry error reporting.

Deliberately narrow. Sentry is used for one thing: grouping *unhandled server
exceptions* so a repeated traceback becomes one issue with a count. It is not a
second trace store (``traces_sample_rate=0.0``; spans go to OTLP), not a log
shipper, and not a session/performance product.

What is switched off, and why:

``default_integrations=False``
    Only ``StarletteIntegration`` is installed. That removes the logging,
    httpx/requests, redis and stdlib breadcrumb integrations, which is where
    request payloads and provider response bodies normally leak into Sentry.

``max_request_body_size="never"`` / ``send_default_pii=False``
    No request body, no cookies, no client IP, no user object.

``include_local_variables=False``
    Sentry otherwise attaches frame locals, which for this codebase can contain
    tenant records, prompts and provider responses.

``traces_sample_rate=0.0``
    No transactions. Distributed traces are OTLP's job; duplicating them would
    double free-tier quota for no added information.

``before_send`` / ``before_breadcrumb``
    Last line of defence, and the only place that decides what an event may
    contain. It rebuilds every field from an allowlist rather than filtering the
    SDK's output, because filtering is what let a raw path through before.

Two rules are absolute here:

1. **No raw request path, ever.** The only path that may leave the process is a
   route *template* (``/api/v1/missions/{mission_id}``) taken from
   ``scope["route"].path`` via ``propagation.current_route_template()``. When no
   template was resolved — 404s, failures before routing, background work — the
   ``url`` field is omitted entirely. ``request`` then carries the method only.
   The request URL, the SDK ``transaction`` name and navigation breadcrumbs are
   all raw-path carriers and are not trusted.
2. **No source and no locals.** Stacktrace frames are rebuilt to code-only
   fields. ``vars`` (frame locals), ``context_line``, ``pre_context``,
   ``post_context`` and ``source`` are dropped even if an integration added
   them.

The DSN is read from the environment by the SDK caller and is never logged or
returned here.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Mapping, Optional

from services.telemetry.config import TelemetryConfig
from services.telemetry.propagation import current_route_template
from services.telemetry.sanitize import (
    is_safe_route_template,
    scrub_mapping,
    scrub_text,
)

logger = logging.getLogger("kanyoza.telemetry.sentry")

# Sentry event contexts that carry runtime information only.
_CONTEXT_ALLOWLIST = frozenset({"runtime", "os", "device", "trace"})

# Breadcrumb categories that are structural and payload-free. ``navigation`` and
# ``ui.*`` are excluded because their message/data *is* a path or a label, which
# is the same leak as exporting the request URL.
_BREADCRUMB_CATEGORY_ALLOWLIST = frozenset({"exception", "sentry.event"})

# Breadcrumb data keys that are codes rather than content.
_BREADCRUMB_DATA_ALLOWLIST = frozenset(
    {"http.method", "method", "status_code", "level", "handled"}
)

# Stacktrace frame fields that are code identity only: no `vars` (locals), no
# `context_line`/`pre_context`/`post_context` (source), no `source`, no
# `raw_function`, no `regs`, no `package`/`symbol` (redundant).
_FRAME_STRING_FIELDS = ("module", "function")
_FRAME_INT_FIELDS = ("lineno", "colno")
_FRAME_MAX_FRAMES = 50
_FRAME_MAX_PATH_DEPTH = 2


@dataclass
class SentryState:
    status: str
    reason: str = ""


def _trusted_route_template() -> str:
    """The request's route template, or ``""`` when none was resolved.

    Never ``None``-to-raw-path: an unresolved route means "omit the path".
    """
    try:
        template = current_route_template()
    except Exception:  # noqa: BLE001 - telemetry must never raise
        return ""
    return template if is_safe_route_template(template) else ""


def _safe_frame_path(frame: Mapping[str, Any]) -> str:
    """Last two components of a frame path, so no home dir or user name leaves.

    ``/home/someone/app/services/director/api.py`` becomes
    ``director/api.py``. Enough to group by file, not enough to identify a host.
    """
    for key in ("filename", "abs_path"):
        raw = frame.get(key)
        if not isinstance(raw, str) or not raw.strip():
            continue
        parts = [part for part in raw.replace("\\", "/").split("/") if part and part != "."]
        if not parts:
            continue
        return "/".join(parts[-_FRAME_MAX_PATH_DEPTH:])[:120]
    return ""


def _sanitize_frame(frame: Mapping[str, Any]) -> dict[str, Any]:
    """Rebuild one frame from code-only fields."""
    clean: dict[str, Any] = {}
    path = _safe_frame_path(frame)
    if path:
        clean["filename"] = path
    for key in _FRAME_STRING_FIELDS:
        value = frame.get(key)
        if isinstance(value, str) and value:
            clean[key] = value[:120]
    for key in _FRAME_INT_FIELDS:
        value = frame.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            clean[key] = value
    in_app = frame.get("in_app")
    if isinstance(in_app, bool):
        clean["in_app"] = in_app
    return clean


def _sanitize_stacktrace(stacktrace: Any) -> Optional[dict[str, Any]]:
    """Code-only stacktrace. Drops locals and source context unconditionally.

    The SDK is already configured with ``include_local_variables=False``; this
    is the structural guarantee that does not depend on SDK behaviour or on an
    integration adding fields later.
    """
    if not isinstance(stacktrace, Mapping):
        return None
    frames = stacktrace.get("frames")
    if not isinstance(frames, list):
        return None
    kept = [
        _sanitize_frame(frame)
        for frame in frames[:_FRAME_MAX_FRAMES]
        if isinstance(frame, Mapping)
    ]
    return {"frames": kept} if kept else None


def sanitize_event(event: Mapping[str, Any], _hint: Any = None) -> dict[str, Any]:
    """Rebuild a Sentry event from allowlisted pieces only."""
    route_template = _trusted_route_template()

    clean: dict[str, Any] = {
        "event_id": event.get("event_id"),
        "timestamp": event.get("timestamp"),
        "platform": event.get("platform", "python"),
        "level": event.get("level", "error"),
        "environment": event.get("environment"),
        "release": event.get("release"),
        # The SDK sets `transaction` to the matched route *or*, depending on
        # version and failure point, to the raw request path. Only our own
        # validated template is trusted; anything else becomes None.
        "transaction": route_template or None,
        "logger": event.get("logger"),
        "server_name": None,
    }

    # The request URL is never exported. Only the method, plus the route
    # template when the router actually resolved one.
    request = event.get("request")
    sanitized_request: dict[str, Any] = {}
    if isinstance(request, Mapping):
        method = str(request.get("method", "") or "")[:16]
        if method:
            sanitized_request["method"] = method
    if route_template:
        sanitized_request["url"] = route_template
    if sanitized_request:
        clean["request"] = sanitized_request

    exception = event.get("exception")
    if isinstance(exception, Mapping):
        values = exception.get("values")
        if isinstance(values, list):
            sanitized_values = []
            for item in values[:5]:
                if not isinstance(item, Mapping):
                    continue
                entry: dict[str, Any] = {
                    "type": str(item.get("type", ""))[:120],
                    "value": scrub_text(item.get("value", ""), limit=400),
                }
                stacktrace = _sanitize_stacktrace(item.get("stacktrace"))
                if stacktrace:
                    entry["stacktrace"] = stacktrace
                mechanism = item.get("mechanism")
                if isinstance(mechanism, Mapping):
                    entry["mechanism"] = {
                        "type": str(mechanism.get("type", ""))[:64],
                        "handled": bool(mechanism.get("handled", False)),
                    }
                sanitized_values.append(entry)
            if sanitized_values:
                clean["exception"] = {"values": sanitized_values}

    tags = event.get("tags")
    if isinstance(tags, Mapping):
        clean["tags"] = scrub_mapping(dict(tags))
    extra = event.get("extra")
    if isinstance(extra, Mapping):
        clean["extra"] = scrub_mapping(dict(extra))
    contexts = event.get("contexts")
    if isinstance(contexts, Mapping):
        clean["contexts"] = {
            key: scrub_mapping(value)
            for key, value in contexts.items()
            if str(key) in _CONTEXT_ALLOWLIST
        }

    breadcrumbs = event.get("breadcrumbs")
    if isinstance(breadcrumbs, Mapping) and isinstance(breadcrumbs.get("values"), list):
        kept = []
        for crumb in breadcrumbs["values"][-10:]:
            if not isinstance(crumb, Mapping):
                continue
            sanitized = sanitize_breadcrumb(crumb)
            if sanitized:
                kept.append(sanitized)
        clean["breadcrumbs"] = {"values": kept}

    # user, modules, sdk packages, debug images and fingerprint are dropped:
    # user is personal data, the rest adds noise we cannot verify.
    return {key: value for key, value in clean.items() if value is not None}


def sanitize_breadcrumb(crumb: Mapping[str, Any], _hint: Any = None) -> Optional[dict[str, Any]]:
    """Keep only structural breadcrumbs, with any data scrubbed."""
    category = str(crumb.get("category", ""))
    if category not in _BREADCRUMB_CATEGORY_ALLOWLIST:
        return None
    clean: dict[str, Any] = {
        "type": str(crumb.get("type", "default"))[:32],
        "category": category,
        "level": str(crumb.get("level", "info"))[:16],
        "timestamp": crumb.get("timestamp"),
    }
    message = crumb.get("message")
    if message:
        clean["message"] = scrub_text(message, limit=200)
    data = crumb.get("data")
    if isinstance(data, Mapping):
        # Codes only. Paths (`to`/`from`/`url`) and free-form data are dropped:
        # a breadcrumb is not a channel for identifiers or payloads.
        kept = {
            key: value
            for key, value in data.items()
            if str(key) in _BREADCRUMB_DATA_ALLOWLIST
            and isinstance(value, (int, float, bool))
        }
        if kept:
            clean["data"] = kept
    return clean


def build_sentry_options(config: TelemetryConfig, *, dsn: str, release: str = "") -> dict[str, Any]:
    """Options dict for ``sentry_sdk.init``. Contains the DSN; never log it."""
    return {
        "dsn": dsn,
        "environment": config.environment,
        "release": release or config.service_version or None,
        "send_default_pii": False,
        "traces_sample_rate": 0.0,
        "attach_stacktrace": False,
        "include_local_variables": False,
        "max_breadcrumbs": config.sentry_max_breadcrumbs,
        "max_request_body_size": "never",
        "default_integrations": False,
        "auto_enabling_integrations": False,
        "before_send": sanitize_event,
        "before_breadcrumb": sanitize_breadcrumb,
        "server_name": None,
        "shutdown_timeout": config.shutdown_timeout_ms / 1000.0,
    }


def install_sentry(config: TelemetryConfig, *, dsn: str) -> SentryState:
    """Initialise Sentry error reporting. Never raises."""
    if config.sentry_dsn_reason:
        return SentryState(status="unavailable", reason=config.sentry_dsn_reason)
    if not dsn:
        return SentryState(status="unavailable", reason="dsn_missing")
    try:
        import sentry_sdk
        from sentry_sdk.integrations.starlette import StarletteIntegration
    except ImportError:
        return SentryState(status="unavailable", reason="sentry_package_missing")

    options = build_sentry_options(config, dsn=dsn)
    try:
        sentry_sdk.init(
            **options,
            integrations=[
                StarletteIntegration(
                    transaction_style="endpoint",
                    middleware_spans=False,
                    # Only server-side failures; 4xx is expected client traffic.
                    failed_request_status_codes={500, 501, 502, 503, 504},
                )
            ],
        )
    except Exception as exc:  # noqa: BLE001
        return SentryState(status="unavailable", reason=f"sentry_init_failed:{type(exc).__name__}")
    return SentryState(status="active")


def capture_exception(exc: BaseException, *, boundary: str = "") -> None:
    """Report one exception. No-op when Sentry was never initialised."""
    try:
        import sentry_sdk

        if sentry_sdk.get_client().is_active() is False:
            return
        with sentry_sdk.new_scope() as scope:
            if boundary:
                scope.set_tag("kdo.boundary", str(boundary)[:64])
            sentry_sdk.capture_exception(exc)
    except Exception:  # noqa: BLE001 - telemetry must never break the caller
        return


def flush(timeout_seconds: float = 2.0) -> None:
    try:
        import sentry_sdk

        sentry_sdk.flush(timeout=timeout_seconds)
    except Exception:  # noqa: BLE001
        return
