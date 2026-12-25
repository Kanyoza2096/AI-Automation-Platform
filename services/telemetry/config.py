"""Configuration for optional outbound telemetry.

Every switch is OFF unless an operator sets it explicitly. Nothing here reads,
stores or reports a secret value: the OTLP header string and the Sentry DSN are
read only to be handed to the exporter SDK, and are never logged, returned in a
status payload, or persisted.

Environment surface (all optional):

    KDO_TELEMETRY_OTLP_ENABLED      "true" enables OTLP span export. Default off.
    KDO_TELEMETRY_SENTRY_ENABLED    "true" enables Sentry error reporting. Default off.

Standard OpenTelemetry variables are honoured for everything else:

    OTEL_EXPORTER_OTLP_ENDPOINT     e.g. https://otlp-gateway-<zone>.grafana.net/otlp
    OTEL_EXPORTER_OTLP_HEADERS      exporter auth headers, "Authorization=Basic ..."
    OTEL_SERVICE_NAME               defaults to "kdo-<service_mode>"
    OTEL_SERVICE_VERSION            defaults to the platform version
    OTEL_TRACES_SAMPLER_ARG         0.0-1.0 head sampling ratio, default 0.1

Sentry uses the standard ``SENTRY_DSN`` variable.

Bounded knobs (clamped, never trusted blindly):

    KDO_TELEMETRY_SAMPLE_RATIO        overrides OTEL_TRACES_SAMPLER_ARG
    KDO_TELEMETRY_MAX_QUEUE_SIZE      spans buffered in memory
    KDO_TELEMETRY_MAX_EXPORT_BATCH    spans per export request
    KDO_TELEMETRY_EXPORT_TIMEOUT_MS   per-request exporter timeout
    KDO_TELEMETRY_SCHEDULE_DELAY_MS   batch flush interval
    KDO_TELEMETRY_SHUTDOWN_TIMEOUT_MS maximum flush time at shutdown
    KDO_TELEMETRY_SENTRY_MAX_BREADCRUMBS
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Mapping
from urllib.parse import urlparse

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "host.docker.internal"})

# Conservative defaults: a free-tier destination must never be able to apply
# back-pressure to the application, and a single request must not be able to
# fill the queue.
DEFAULT_SAMPLE_RATIO = 0.1
DEFAULT_MAX_QUEUE_SIZE = 1024
DEFAULT_MAX_EXPORT_BATCH = 256
DEFAULT_EXPORT_TIMEOUT_MS = 10_000
DEFAULT_SCHEDULE_DELAY_MS = 5_000
DEFAULT_SHUTDOWN_TIMEOUT_MS = 5_000
DEFAULT_SENTRY_MAX_BREADCRUMBS = 10
DEFAULT_MAX_ATTRIBUTE_LENGTH = 160

LIMITS = {
    "sample_ratio": (0.0, 1.0),
    "max_queue_size": (64, 8192),
    "max_export_batch": (16, 2048),
    "export_timeout_ms": (1000, 30_000),
    "schedule_delay_ms": (500, 60_000),
    "shutdown_timeout_ms": (500, 15_000),
    "sentry_max_breadcrumbs": (0, 50),
}


def _text(env: Mapping[str, str], name: str) -> str:
    return str(env.get(name, "") or "").strip()


def _flag(env: Mapping[str, str], name: str) -> bool:
    return _text(env, name).lower() in _TRUE_VALUES


def _number(env: Mapping[str, str], name: str, default: float, bounds: tuple[float, float]) -> float:
    raw = _text(env, name)
    low, high = bounds
    if not raw:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if value != value:  # NaN
        return default
    return max(low, min(high, value))


def parse_otlp_headers(raw: str) -> dict[str, str]:
    """Parse the standard ``key=value,key=value`` OTLP header string."""
    headers: dict[str, str] = {}
    for pair in str(raw or "").split(","):
        name, _, value = pair.partition("=")
        name = name.strip()
        if name and value:
            headers[name] = value.strip()
    return headers


def validate_endpoint(endpoint: str) -> str:
    """Return an empty string when the endpoint is usable, else a reason code.

    HTTPS is required. Plain HTTP is allowed only for loopback hosts so a local
    collector can be tested; anything else would ship telemetry in clear.
    A URL carrying userinfo is refused because that is a credential in a URL
    that would end up in exporter error strings.
    """
    if not endpoint:
        return "endpoint_missing"
    parsed = urlparse(endpoint)
    if parsed.scheme not in ("http", "https"):
        return "endpoint_scheme_invalid"
    if parsed.username or parsed.password:
        return "endpoint_contains_credentials"
    if parsed.scheme == "http" and (parsed.hostname or "") not in _LOCAL_HOSTS:
        return "endpoint_not_https"
    if not parsed.hostname:
        return "endpoint_host_missing"
    return ""


@dataclass(frozen=True)
class TelemetryConfig:
    otlp_enabled: bool = False
    sentry_enabled: bool = False
    endpoint: str = ""
    endpoint_reason: str = "endpoint_missing"
    headers: Mapping[str, str] = field(default_factory=dict)
    service_name: str = "kdo"
    service_version: str = ""
    environment: str = "unknown"
    sample_ratio: float = DEFAULT_SAMPLE_RATIO
    max_queue_size: int = DEFAULT_MAX_QUEUE_SIZE
    max_export_batch: int = DEFAULT_MAX_EXPORT_BATCH
    export_timeout_ms: int = DEFAULT_EXPORT_TIMEOUT_MS
    schedule_delay_ms: int = DEFAULT_SCHEDULE_DELAY_MS
    shutdown_timeout_ms: int = DEFAULT_SHUTDOWN_TIMEOUT_MS
    sentry_max_breadcrumbs: int = DEFAULT_SENTRY_MAX_BREADCRUMBS
    sentry_dsn_configured: bool = False
    sentry_dsn_reason: str = "dsn_missing"

    @property
    def endpoint_usable(self) -> bool:
        return self.endpoint_reason == ""

    @property
    def enabled(self) -> bool:
        return self.otlp_enabled or self.sentry_enabled

    def describe(self) -> dict[str, object]:
        """Sanitized snapshot for a single startup log line.

        Never contains the endpoint URL, OTLP headers or the Sentry DSN.
        """
        return {
            "otlp_enabled": self.otlp_enabled,
            "otlp_ready": self.otlp_enabled and self.endpoint_usable,
            "otlp_endpoint_reason": self.endpoint_reason,
            "otlp_headers_configured": bool(self.headers),
            "sentry_enabled": self.sentry_enabled,
            "sentry_dsn_configured": self.sentry_dsn_configured,
            "sentry_dsn_reason": self.sentry_dsn_reason,
            "service_name": self.service_name,
            "environment": self.environment,
            "sample_ratio": self.sample_ratio,
            "max_queue_size": self.max_queue_size,
            "max_export_batch": self.max_export_batch,
            "export_timeout_ms": self.export_timeout_ms,
            "schedule_delay_ms": self.schedule_delay_ms,
            "shutdown_timeout_ms": self.shutdown_timeout_ms,
        }

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        default_service_name: str = "kdo",
        default_version: str = "",
        default_environment: str = "unknown",
    ) -> "TelemetryConfig":
        source = os.environ if env is None else env

        endpoint = _text(source, "OTEL_EXPORTER_OTLP_ENDPOINT")

        sampler_arg = _text(source, "OTEL_TRACES_SAMPLER_ARG")
        ratio_default = DEFAULT_SAMPLE_RATIO
        if sampler_arg:
            ratio_default = _number(
                {"OTEL_TRACES_SAMPLER_ARG": sampler_arg},
                "OTEL_TRACES_SAMPLER_ARG",
                DEFAULT_SAMPLE_RATIO,
                LIMITS["sample_ratio"],
            )
        sample_ratio = _number(
            source, "KDO_TELEMETRY_SAMPLE_RATIO", ratio_default, LIMITS["sample_ratio"]
        )

        dsn = _text(source, "SENTRY_DSN")
        if not dsn:
            dsn_reason = "dsn_missing"
        elif not dsn.startswith("https://"):
            dsn_reason = "dsn_not_https"
        else:
            dsn_reason = ""

        return cls(
            otlp_enabled=_flag(source, "KDO_TELEMETRY_OTLP_ENABLED"),
            sentry_enabled=_flag(source, "KDO_TELEMETRY_SENTRY_ENABLED"),
            endpoint=endpoint,
            endpoint_reason=validate_endpoint(endpoint),
            headers=parse_otlp_headers(_text(source, "OTEL_EXPORTER_OTLP_HEADERS")),
            service_name=_text(source, "OTEL_SERVICE_NAME") or default_service_name,
            service_version=_text(source, "OTEL_SERVICE_VERSION") or default_version,
            environment=_text(source, "OTEL_DEPLOYMENT_ENVIRONMENT") or default_environment,
            sample_ratio=sample_ratio,
            max_queue_size=int(
                _number(source, "KDO_TELEMETRY_MAX_QUEUE_SIZE", DEFAULT_MAX_QUEUE_SIZE, LIMITS["max_queue_size"])
            ),
            max_export_batch=int(
                _number(source, "KDO_TELEMETRY_MAX_EXPORT_BATCH", DEFAULT_MAX_EXPORT_BATCH, LIMITS["max_export_batch"])
            ),
            export_timeout_ms=int(
                _number(source, "KDO_TELEMETRY_EXPORT_TIMEOUT_MS", DEFAULT_EXPORT_TIMEOUT_MS, LIMITS["export_timeout_ms"])
            ),
            schedule_delay_ms=int(
                _number(source, "KDO_TELEMETRY_SCHEDULE_DELAY_MS", DEFAULT_SCHEDULE_DELAY_MS, LIMITS["schedule_delay_ms"])
            ),
            shutdown_timeout_ms=int(
                _number(source, "KDO_TELEMETRY_SHUTDOWN_TIMEOUT_MS", DEFAULT_SHUTDOWN_TIMEOUT_MS, LIMITS["shutdown_timeout_ms"])
            ),
            sentry_max_breadcrumbs=int(
                _number(
                    source,
                    "KDO_TELEMETRY_SENTRY_MAX_BREADCRUMBS",
                    DEFAULT_SENTRY_MAX_BREADCRUMBS,
                    LIMITS["sentry_max_breadcrumbs"],
                )
            ),
            sentry_dsn_configured=bool(dsn),
            sentry_dsn_reason=dsn_reason,
        )
