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
    contain: request reduced to method + path (query string dropped, since
    OAuth callbacks carry ``code``/``state``), headers dropped, extra/contexts
    scrubbed with the shared redactor, breadcrumbs scrubbed and bounded.

The DSN is read from the environment by the SDK caller and is never logged or
returned here.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Mapping, Optional

from services.telemetry.config import TelemetryConfig
from services.telemetry.sanitize import scrub_mapping, scrub_text

logger = logging.getLogger("kanyoza.telemetry.sentry")

# Sentry event contexts that carry runtime information only.
_CONTEXT_ALLOWLIST = frozenset({"runtime", "os", "device", "trace"})

# Breadcrumb categories that are structural (route changes, explicit user
# actions) rather than payload-carrying.
_BREADCRUMB_CATEGORY_ALLOWLIST = frozenset({"exception", "sentry.event", "navigation"})


@dataclass
class SentryState:
    status: str
    reason: str = ""


def _safe_path(url: Any) -> str:
    """Reduce a request URL to a path. Drops scheme, host and query string."""
    text = str(url or "")
    if not text:
        return ""
    without_scheme = text.split("://", 1)[-1]
    path = "/" + without_scheme.split("/", 1)[1] if "/" in without_scheme else "/"
    return path.split("?", 1)[0][:256]


def sanitize_event(event: Mapping[str, Any], _hint: Any = None) -> dict[str, Any]:
    """Rebuild a Sentry event from allowlisted pieces only."""
    clean: dict[str, Any] = {
        "event_id": event.get("event_id"),
        "timestamp": event.get("timestamp"),
        "platform": event.get("platform", "python"),
        "level": event.get("level", "error"),
        "environment": event.get("environment"),
        "release": event.get("release"),
        "transaction": scrub_text(event.get("transaction", ""), limit=120) or None,
        "logger": event.get("logger"),
        "server_name": None,
    }

    request = event.get("request")
    if isinstance(request, Mapping):
        clean["request"] = {
            "method": str(request.get("method", ""))[:16],
            "url": _safe_path(request.get("url")),
        }

    exception = event.get("exception")
    if isinstance(exception, Mapping):
        values = exception.get("values")
        if isinstance(values, list):
            clean["exception"] = {
                "values": [
                    {
                        "type": str(item.get("type", ""))[:120],
                        "value": scrub_text(item.get("value", ""), limit=400),
                        "stacktrace": item.get("stacktrace"),
                        "mechanism": {"type": str((item.get("mechanism") or {}).get("type", ""))[:64]},
                    }
                    for item in values[:5]
                    if isinstance(item, Mapping)
                ]
            }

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
        scrubbed = scrub_mapping(dict(data))
        if isinstance(scrubbed, Mapping):
            # Only scalars survive: nested structures can carry payloads.
            clean["data"] = {
                key: value
                for key, value in scrubbed.items()
                if isinstance(value, (str, int, float, bool)) and len(str(value)) <= 160
            }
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
