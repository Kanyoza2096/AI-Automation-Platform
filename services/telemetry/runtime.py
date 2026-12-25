"""Install and shut down optional outbound telemetry.

One entry point (``install_telemetry``) and one exit point
(``shutdown_telemetry``). Both are total functions: they return a status
instead of raising, because telemetry is never allowed to prevent the
application from booting or serving.

State is process-global and read by ``telemetry_status()``, which is what a
health or diagnostics route may expose. That payload contains booleans, reason
codes and clamped limits only — never an endpoint URL, OTLP header value or
Sentry DSN.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

from services.telemetry.config import TelemetryConfig

logger = logging.getLogger("kanyoza.telemetry")


@dataclass(frozen=True)
class TelemetryInstallResult:
    status: str
    reasons: tuple[str, ...] = ()
    otlp: str = "disabled"
    sentry: str = "disabled"
    config: Optional[TelemetryConfig] = None
    provider: Any = field(default=None, repr=False, compare=False)
    details: Mapping[str, Any] = field(default_factory=dict)

    @property
    def active(self) -> bool:
        return self.status == "active"


_STATE: dict[str, Any] = {"result": None, "installed": False}


def _reason(prefix: str, value: str) -> str:
    return f"{prefix}:{value}" if value else prefix


def install_telemetry(
    app: Any = None,
    *,
    env: Mapping[str, str] | None = None,
    default_service_name: str = "kdo",
    default_version: str = "",
    default_environment: str = "unknown",
) -> TelemetryInstallResult:
    """Configure whatever the environment asked for. Never raises."""
    try:
        config = TelemetryConfig.from_env(
            env,
            default_service_name=default_service_name,
            default_version=default_version,
            default_environment=default_environment,
        )
    except Exception as exc:  # noqa: BLE001
        result = TelemetryInstallResult(status="error", reasons=(f"config_error:{type(exc).__name__}",))
        _record(app, result)
        logger.warning(
            "telemetry.config_failed",
            extra={"event": "telemetry.config_failed", "error_type": type(exc).__name__},
        )
        return result

    if not config.enabled:
        result = TelemetryInstallResult(status="disabled", reasons=("flag_off",), config=config)
        _record(app, result)
        logger.info(
            "telemetry.disabled",
            extra={"event": "telemetry.disabled", "reason": "flag_off"},
        )
        return result

    reasons: list[str] = []
    otlp_status = "disabled"
    sentry_status = "disabled"
    provider = None

    if config.otlp_enabled:
        try:
            from services.telemetry.otel import install_tracer_provider

            export_state = install_tracer_provider(config)
            otlp_status = export_state.status
            provider = export_state.provider
            if export_state.status != "active":
                reasons.append(_reason("otlp", export_state.reason))
        except Exception as exc:  # noqa: BLE001
            otlp_status = "error"
            reasons.append(f"otlp:install_error:{type(exc).__name__}")

    if config.sentry_enabled:
        try:
            import os

            from services.telemetry.sentry import install_sentry

            dsn = (os.environ if env is None else env).get("SENTRY_DSN", "")
            sentry_state = install_sentry(config, dsn=dsn)
            sentry_status = sentry_state.status
            if sentry_state.status != "active":
                reasons.append(_reason("sentry", sentry_state.reason))
        except Exception as exc:  # noqa: BLE001
            sentry_status = "error"
            reasons.append(f"sentry:install_error:{type(exc).__name__}")

    if otlp_status == "active" or sentry_status == "active":
        status = "active" if not reasons else "degraded"
    else:
        status = "unavailable"

    result = TelemetryInstallResult(
        status=status,
        reasons=tuple(reasons),
        otlp=otlp_status,
        sentry=sentry_status,
        config=config,
        provider=provider,
    )
    _record(app, result)
    log_extra = dict(config.describe())
    log_extra.update(
        {
            "event": "telemetry.install",
            "status": status,
            "otlp": otlp_status,
            "sentry": sentry_status,
            "reasons": ",".join(reasons)[:200],
        }
    )
    log = logger.warning if status in ("unavailable", "degraded") else logger.info
    log("telemetry.install", extra=log_extra)
    return result


def _record(app: Any, result: TelemetryInstallResult) -> None:
    _STATE["result"] = result
    _STATE["installed"] = True
    if app is not None:
        try:
            app.state.telemetry = result
        except Exception:  # noqa: BLE001
            pass


def shutdown_telemetry(*, timeout_ms: Optional[int] = None) -> None:
    """Flush and close exporters within a bounded budget. Never raises.

    Called once at shutdown. Local Render logs remain the durable record; this
    only tries to hand buffered spans to the collector.
    """
    result: Optional[TelemetryInstallResult] = _STATE.get("result")
    if result is None:
        return
    config = result.config
    budget = timeout_ms or (config.shutdown_timeout_ms if config else 5000)
    if result.otlp == "active":
        try:
            provider = result.provider
            if provider is not None:
                provider.force_flush(timeout_millis=budget)
                provider.shutdown()
        except Exception:  # noqa: BLE001
            logger.debug("telemetry.otlp.shutdown_failed", exc_info=True)
    if result.sentry == "active":
        try:
            from services.telemetry.sentry import flush

            flush(timeout_seconds=min(5.0, budget / 1000.0))
        except Exception:  # noqa: BLE001
            logger.debug("telemetry.sentry.shutdown_failed", exc_info=True)
    logger.info("telemetry.shutdown", extra={"event": "telemetry.shutdown", "status": result.status})


def telemetry_status() -> dict[str, Any]:
    """Sanitized status. Safe to expose on an authenticated diagnostics route."""
    result: Optional[TelemetryInstallResult] = _STATE.get("result")
    if result is None:
        return {"status": "not_installed", "otlp": "disabled", "sentry": "disabled"}
    payload: dict[str, Any] = {
        "status": result.status,
        "otlp": result.otlp,
        "sentry": result.sentry,
        "reasons": list(result.reasons),
    }
    if result.config is not None:
        described = result.config.describe()
        # Never expose the endpoint URL or header values, even though they are
        # not secrets: exporter URLs are easy to confuse with credentials.
        described.pop("otlp_headers_configured", None)
        payload["config"] = described
    return payload


def reset_for_tests() -> None:
    """Clear process state. Test-only helper."""
    _STATE["result"] = None
    _STATE["installed"] = False


def current_config() -> Optional[TelemetryConfig]:
    result: Optional[TelemetryInstallResult] = _STATE.get("result")
    return result.config if result else None


def capture_exception(exc: BaseException, *, boundary: str = "") -> None:
    """Report an exception to Sentry when it is active; otherwise do nothing."""
    from services.telemetry.sentry import capture_exception as _capture

    _capture(exc, boundary=boundary)
