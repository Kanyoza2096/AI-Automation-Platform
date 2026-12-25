"""Runtime install/shutdown contracts: off by default, total, and non-leaking."""

from __future__ import annotations

import pytest

from services.telemetry import runtime


@pytest.fixture(autouse=True)
def _reset_state():
    runtime.reset_for_tests()
    yield
    runtime.reset_for_tests()


@pytest.fixture
def isolated_otel_global(monkeypatch):
    holder = {}

    monkeypatch.setattr(
        "opentelemetry.trace.set_tracer_provider",
        lambda provider: holder.__setitem__("provider", provider),
    )
    monkeypatch.setattr(
        "opentelemetry.trace.get_tracer_provider",
        lambda: holder.get("provider"),
    )
    return holder


class _App:
    def __init__(self):
        from types import SimpleNamespace

        self.state = SimpleNamespace()


def test_default_environment_installs_nothing():
    app = _App()
    result = runtime.install_telemetry(app, env={})

    assert result.status == "disabled"
    assert result.reasons == ("flag_off",)
    assert result.otlp == "disabled"
    assert result.sentry == "disabled"
    assert result.provider is None
    assert app.state.telemetry is result
    assert runtime.telemetry_status()["status"] == "disabled"


def test_otlp_enabled_without_endpoint_reports_the_reason():
    result = runtime.install_telemetry(None, env={"KDO_TELEMETRY_OTLP_ENABLED": "true"})
    assert result.status == "unavailable"
    assert result.otlp == "unavailable"
    assert "otlp:endpoint_missing" in result.reasons


def test_otlp_enabled_with_plain_http_endpoint_stays_unavailable():
    result = runtime.install_telemetry(
        None,
        env={
            "KDO_TELEMETRY_OTLP_ENABLED": "true",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector.example.com/otlp",
        },
    )
    assert result.status == "unavailable"
    assert "otlp:endpoint_not_https" in result.reasons


def test_sentry_enabled_without_dsn_reports_the_reason():
    result = runtime.install_telemetry(None, env={"KDO_TELEMETRY_SENTRY_ENABLED": "true"})
    assert result.sentry == "unavailable"
    assert "sentry:dsn_missing" in result.reasons


def test_sentry_enabled_with_non_https_dsn_is_refused():
    result = runtime.install_telemetry(
        None,
        env={
            "KDO_TELEMETRY_SENTRY_ENABLED": "true",
            "SENTRY_DSN": "http://publickey@sentry.example.com/1",
        },
    )
    assert result.sentry == "unavailable"
    assert "sentry:dsn_not_https" in result.reasons


def test_install_is_total_on_garbage_values():
    result = runtime.install_telemetry(
        None,
        env={
            "KDO_TELEMETRY_OTLP_ENABLED": "true",
            "KDO_TELEMETRY_SAMPLE_RATIO": "NaN-ish",
            "KDO_TELEMETRY_MAX_QUEUE_SIZE": "abc",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "::not a url::",
        },
    )
    assert result.status in ("unavailable", "degraded")


def test_install_never_raises_when_a_component_explodes(monkeypatch):
    def _boom(config):
        raise RuntimeError("provider construction exploded")

    monkeypatch.setattr("services.telemetry.otel.install_tracer_provider", _boom)
    result = runtime.install_telemetry(
        None,
        env={
            "KDO_TELEMETRY_OTLP_ENABLED": "true",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "https://otlp-gateway-eu-west-0.grafana.net/otlp",
        },
    )
    assert result.status == "unavailable"
    assert any("install_error" in reason for reason in result.reasons)


def test_status_payload_never_contains_endpoint_headers_or_dsn():
    runtime.install_telemetry(
        None,
        env={
            "KDO_TELEMETRY_OTLP_ENABLED": "true",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "https://otlp-gateway-eu-west-0.grafana.net/otlp",
            "OTEL_EXPORTER_OTLP_HEADERS": "Authorization=Basic c2VjcmV0dG9rZW4=",
        },
    )
    rendered = str(runtime.telemetry_status())
    assert "grafana.net" not in rendered
    assert "c2VjcmV0dG9rZW4" not in rendered
    assert "Authorization" not in rendered


def test_active_install_then_shutdown_flushes(isolated_otel_global, monkeypatch):
    class _Exporter:
        def __init__(self, **kwargs):
            self.spans = []
            self.closed = False
            self.flushed = 0

        def export(self, spans):
            from opentelemetry.sdk.trace.export import SpanExportResult

            self.spans.extend(spans)
            return SpanExportResult.SUCCESS

        def shutdown(self):
            self.closed = True

        def force_flush(self, timeout_millis=30000):
            self.flushed += 1
            return True

    created = {}

    def _factory(**kwargs):
        created["exporter"] = _Exporter(**kwargs)
        return created["exporter"]

    monkeypatch.setattr(
        "opentelemetry.exporter.otlp.proto.http.trace_exporter.OTLPSpanExporter", _factory
    )

    result = runtime.install_telemetry(
        None,
        env={
            "KDO_TELEMETRY_OTLP_ENABLED": "true",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "https://otlp-gateway-eu-west-0.grafana.net/otlp",
            "KDO_TELEMETRY_SHUTDOWN_TIMEOUT_MS": "1000",
        },
    )
    assert result.status == "active"
    assert runtime.telemetry_status()["otlp"] == "active"

    runtime.shutdown_telemetry()
    assert created["exporter"].closed is True


def test_shutdown_never_raises_when_a_provider_is_broken():
    class _Provider:
        def force_flush(self, timeout_millis=30000):
            raise RuntimeError("flush exploded")

        def shutdown(self):
            raise RuntimeError("shutdown exploded")

    runtime._STATE["result"] = runtime.TelemetryInstallResult(
        status="active", otlp="active", provider=_Provider()
    )
    runtime.shutdown_telemetry()


def test_shutdown_without_install_is_a_noop():
    runtime.shutdown_telemetry()


def test_repeated_install_replaces_state_without_raising(isolated_otel_global, monkeypatch):
    monkeypatch.setattr(
        "opentelemetry.exporter.otlp.proto.http.trace_exporter.OTLPSpanExporter",
        lambda **kwargs: object(),
    )
    env = {
        "KDO_TELEMETRY_OTLP_ENABLED": "true",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "https://otlp-gateway-eu-west-0.grafana.net/otlp",
    }
    first = runtime.install_telemetry(None, env=env)
    second = runtime.install_telemetry(None, env=env)
    assert first.status == "active"
    # Second install must not silently replace the process provider.
    assert second.status == "unavailable"
    assert "otlp:provider_already_configured" in second.reasons


def test_capture_exception_without_sentry_is_a_noop():
    runtime.capture_exception(RuntimeError("nothing listening"))


def test_service_name_and_environment_defaults_are_applied():
    result = runtime.install_telemetry(
        None, env={}, default_service_name="kdo-web", default_version="9.9.9", default_environment="staging"
    )
    assert result.config is not None
    assert result.config.service_name == "kdo-web"
    assert result.config.service_version == "9.9.9"
    assert result.config.environment == "staging"
