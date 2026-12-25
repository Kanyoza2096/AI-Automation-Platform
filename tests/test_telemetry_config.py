"""Feature-flag, endpoint and limit contracts for telemetry configuration."""

from __future__ import annotations

import pytest

from services.telemetry.config import (
    DEFAULT_SAMPLE_RATIO,
    LIMITS,
    TelemetryConfig,
    parse_otlp_headers,
    validate_endpoint,
)


def test_disabled_by_default_with_an_empty_environment():
    config = TelemetryConfig.from_env({})
    assert config.otlp_enabled is False
    assert config.sentry_enabled is False
    assert config.enabled is False
    assert config.sample_ratio == DEFAULT_SAMPLE_RATIO


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on"])
def test_truthy_flag_values_enable(value):
    config = TelemetryConfig.from_env({"KDO_TELEMETRY_OTLP_ENABLED": value})
    assert config.otlp_enabled is True


@pytest.mark.parametrize("value", ["", "0", "false", "no", "off", "enabled", "maybe"])
def test_non_truthy_flag_values_stay_off(value):
    config = TelemetryConfig.from_env({"KDO_TELEMETRY_OTLP_ENABLED": value})
    assert config.otlp_enabled is False


@pytest.mark.parametrize(
    "endpoint, expected",
    [
        ("", "endpoint_missing"),
        ("ftp://collector.example.com/otlp", "endpoint_scheme_invalid"),
        ("http://collector.example.com/otlp", "endpoint_not_https"),
        ("http://localhost:4318/v1/traces", ""),
        ("http://127.0.0.1:4318/v1/traces", ""),
        ("https://otlp-gateway-eu-west-0.grafana.net/otlp", ""),
        ("https://user:pw@otlp.example.com/otlp", "endpoint_contains_credentials"),
    ],
)
def test_endpoint_validation(endpoint, expected):
    assert validate_endpoint(endpoint) == expected


def test_plain_http_is_refused_outside_loopback():
    config = TelemetryConfig.from_env(
        {
            "KDO_TELEMETRY_OTLP_ENABLED": "true",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector.example.com/otlp",
        }
    )
    assert config.otlp_enabled is True
    assert config.endpoint_usable is False
    assert config.describe()["otlp_ready"] is False


@pytest.mark.parametrize(
    "env, field, expected",
    [
        ({"KDO_TELEMETRY_SAMPLE_RATIO": "5"}, "sample_ratio", 1.0),
        ({"KDO_TELEMETRY_SAMPLE_RATIO": "-1"}, "sample_ratio", 0.0),
        ({"KDO_TELEMETRY_SAMPLE_RATIO": "not-a-number"}, "sample_ratio", DEFAULT_SAMPLE_RATIO),
        ({"KDO_TELEMETRY_MAX_QUEUE_SIZE": "999999"}, "max_queue_size", LIMITS["max_queue_size"][1]),
        ({"KDO_TELEMETRY_MAX_QUEUE_SIZE": "1"}, "max_queue_size", LIMITS["max_queue_size"][0]),
        ({"KDO_TELEMETRY_MAX_EXPORT_BATCH": "100000"}, "max_export_batch", LIMITS["max_export_batch"][1]),
        ({"KDO_TELEMETRY_EXPORT_TIMEOUT_MS": "600000"}, "export_timeout_ms", LIMITS["export_timeout_ms"][1]),
        ({"KDO_TELEMETRY_SHUTDOWN_TIMEOUT_MS": "0"}, "shutdown_timeout_ms", LIMITS["shutdown_timeout_ms"][0]),
    ],
)
def test_numeric_knobs_are_clamped(env, field, expected):
    assert getattr(TelemetryConfig.from_env(env), field) == expected


def test_sampler_arg_is_honoured_as_the_default():
    config = TelemetryConfig.from_env({"OTEL_TRACES_SAMPLER_ARG": "0.25"})
    assert config.sample_ratio == 0.25


def test_explicit_kdo_ratio_overrides_the_standard_variable():
    config = TelemetryConfig.from_env(
        {"OTEL_TRACES_SAMPLER_ARG": "0.25", "KDO_TELEMETRY_SAMPLE_RATIO": "0.5"}
    )
    assert config.sample_ratio == 0.5


def test_headers_parse_and_are_never_described():
    config = TelemetryConfig.from_env(
        {
            "KDO_TELEMETRY_OTLP_ENABLED": "true",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "https://otlp-gateway-eu-west-0.grafana.net/otlp",
            "OTEL_EXPORTER_OTLP_HEADERS": "Authorization=Basic abc123==,X-Scope-OrgID=12345",
        }
    )
    assert config.headers == {"Authorization": "Basic abc123==", "X-Scope-OrgID": "12345"}
    described = config.describe()
    assert described["otlp_headers_configured"] is True
    serialized = str(described)
    assert "abc123" not in serialized
    assert "otlp-gateway" not in serialized


def test_malformed_header_string_is_ignored():
    assert parse_otlp_headers("garbage, =,novalue=,a=b") == {"a": "b"}


@pytest.mark.parametrize(
    "dsn, configured, reason",
    [
        ("", False, "dsn_missing"),
        ("http://key@sentry.io/1", True, "dsn_not_https"),
        ("https://key@sentry.io/1", True, ""),
    ],
)
def test_sentry_dsn_is_validated_without_being_stored(dsn, configured, reason):
    config = TelemetryConfig.from_env({"SENTRY_DSN": dsn})
    assert config.sentry_dsn_configured is configured
    assert config.sentry_dsn_reason == reason
    assert "sentry.io" not in str(config.describe())
