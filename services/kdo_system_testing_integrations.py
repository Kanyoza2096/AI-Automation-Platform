"""Read-only subsystem integration probes for the KDO System Testing Engine.

This module lets the engine observe *real, operator-configured* KDO subsystems
without borrowing authority from them. It is deliberately narrow:

* Only bounded HTTP ``GET``/``HEAD`` requests are possible. There is no method
  that issues a mutating verb, opens a shell, writes a database or calls a
  provider.
* Targets come from an explicit registry with fixed, documented paths. A caller
  can never supply a URL, path, host or header through an API or MCP argument.
* HTTPS is required. Plain HTTP is accepted only in an explicit local/test mode
  and only for loopback hosts.
* Every request is restricted to an operator-configured host allowlist,
  redirects are rejected, the response size is capped and the timeout is
  bounded. Response bodies are never returned or retained.
* A missing or unsupported target is reported as ``NOT_CONFIGURED`` or
  ``NOT_TESTED``. It is never counted as a pass.

The probe results are evidence digests, not certification. A local run without
target configuration therefore reports integrations as not configured rather
than certified end-to-end.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Protocol

STATUS_PASS = "PASS"
STATUS_FAIL = "FAIL"
STATUS_BLOCKED = "BLOCKED"
STATUS_NOT_CONFIGURED = "NOT_CONFIGURED"
STATUS_NOT_TESTED = "NOT_TESTED"
STATUS_INCONCLUSIVE = "INCONCLUSIVE"
VALID_STATUSES = (
    STATUS_PASS,
    STATUS_FAIL,
    STATUS_BLOCKED,
    STATUS_NOT_CONFIGURED,
    STATUS_NOT_TESTED,
    STATUS_INCONCLUSIVE,
)

ALLOWED_METHODS = frozenset({"GET", "HEAD"})
SAFE_HEADER_ALLOWLIST = frozenset({"user-agent", "accept", "authorization"})

ENV_PREFIX = "KDO_SYSTEM_TESTING_TARGET_"
ALLOWED_HOSTS_ENV = "KDO_SYSTEM_TESTING_TARGET_ALLOWED_HOSTS"
ALLOW_INSECURE_ENV = "KDO_SYSTEM_TESTING_ALLOW_INSECURE_TARGETS"
TIMEOUT_ENV = "KDO_SYSTEM_TESTING_TARGET_TIMEOUT_SECONDS"
MAX_RESPONSE_BYTES_ENV = "KDO_SYSTEM_TESTING_TARGET_MAX_RESPONSE_BYTES"

DEFAULT_TIMEOUT_SECONDS = 3.0
MAX_TIMEOUT_SECONDS = 10.0
DEFAULT_MAX_RESPONSE_BYTES = 64 * 1024
MAX_MAX_RESPONSE_BYTES = 1024 * 1024

NON_PRODUCTION_ENVIRONMENTS = {
    "staging",
    "sandbox",
    "test",
    "testing",
    "development",
    "dev",
    "local",
}
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
USER_AGENT = "kdo-system-testing-engine/1.0"


class IntegrationConfigError(ValueError):
    """Operator configuration is unusable for a probe."""


class ProbeValidationError(IntegrationConfigError):
    """A target URL failed the pre-flight safety checks."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ProbeTransportError(RuntimeError):
    """The transport could not obtain a safe response."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ProbeTimeout(ProbeTransportError):
    def __init__(self) -> None:
        super().__init__("timeout")


class ProbeRedirectRejected(ProbeTransportError):
    def __init__(self) -> None:
        super().__init__("redirect_rejected")


class ProbeResponseTooLarge(ProbeTransportError):
    def __init__(self) -> None:
        super().__init__("response_too_large")


class ProbeConnectionError(ProbeTransportError):
    def __init__(self, reason: str = "connection_error") -> None:
        super().__init__(reason)


@dataclass(frozen=True)
class SubsystemTarget:
    """One trusted subsystem target with a fixed, documented probe path."""

    target_id: str
    display_name: str
    method: str
    path: str | None
    documented_source: str | None
    requires_auth: bool = False
    probe_supported: bool = True
    unsupported_reason: str | None = None

    @property
    def env_prefix(self) -> str:
        return ENV_PREFIX + self.target_id.upper().replace("-", "_")

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_id": self.target_id,
            "name": self.display_name,
            "method": self.method,
            "path": self.path,
            "documented_source": self.documented_source,
            "requires_auth": self.requires_auth,
            "probe_supported": self.probe_supported,
        }


SUBSYSTEM_TARGETS: tuple[SubsystemTarget, ...] = (
    SubsystemTarget(
        target_id="backend_api",
        display_name="KDO Backend API",
        method="GET",
        path="/health/live",
        documented_source="main.py::_register_health_endpoints (/health/live)",
    ),
    SubsystemTarget(
        target_id="command_center",
        display_name="KDO Command Center API",
        method="GET",
        path="/api/v1/command-center/diagnostics",
        documented_source="routes/command_center_routes.py::command_center_diagnostics",
        requires_auth=True,
    ),
    SubsystemTarget(
        target_id="director",
        display_name="KDO Director",
        method="GET",
        path=None,
        documented_source=None,
        probe_supported=False,
        unsupported_reason="no_documented_read_only_health_route",
    ),
    SubsystemTarget(
        target_id="kcpg_gateway",
        display_name="KCPG Gateway",
        method="GET",
        path=None,
        documented_source=None,
        probe_supported=False,
        unsupported_reason="no_documented_read_only_health_route",
    ),
    SubsystemTarget(
        target_id="supabase",
        display_name="Supabase",
        method="GET",
        path=None,
        documented_source=None,
        probe_supported=False,
        unsupported_reason="no_documented_read_only_health_route",
    ),
)

TARGETS_BY_ID: dict[str, SubsystemTarget] = {
    target.target_id: target for target in SUBSYSTEM_TARGETS
}


@dataclass(frozen=True)
class TargetConfiguration:
    """Resolved operator configuration for one target. Never exposes secrets."""

    target: SubsystemTarget
    base_url: str | None
    bearer_token: str | None
    config_reason: str

    @property
    def configured(self) -> bool:
        return self.config_reason == "configured"

    def to_public_dict(self) -> dict[str, Any]:
        return {
            **self.target.to_dict(),
            "configured": self.configured,
            "config_reason": self.config_reason,
            "endpoint": _redacted_endpoint(self.base_url, self.target.path),
            "auth_configured": bool(self.bearer_token),
            "env_url_key": f"{self.target.env_prefix}_URL",
            "env_token_key": f"{self.target.env_prefix}_BEARER_TOKEN",
        }


@dataclass(frozen=True)
class ProbeHttpResponse:
    """The only transport output the adapter consumes: a status code."""

    status_code: int


class ProbeTransport(Protocol):
    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        timeout: float,
        max_bytes: int,
    ) -> ProbeHttpResponse: ...


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


class UrllibProbeTransport:
    """Default transport: bounded urllib GET/HEAD with proxies and redirects off."""

    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        timeout: float,
        max_bytes: int,
    ) -> ProbeHttpResponse:
        if method not in ALLOWED_METHODS:
            raise ProbeValidationError("method_not_allowed")
        request = urllib.request.Request(url, method=method)
        for key, value in headers.items():
            if key.lower() not in SAFE_HEADER_ALLOWLIST:
                continue
            request.add_header(key, value)
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirectHandler()
        )
        try:
            with opener.open(request, timeout=timeout) as response:
                if method == "GET":
                    body = response.read(max_bytes + 1)
                    if len(body) > max_bytes:
                        raise ProbeResponseTooLarge()
                return ProbeHttpResponse(status_code=int(response.status))
        except urllib.error.HTTPError as exc:
            if 300 <= int(exc.code) < 400:
                raise ProbeRedirectRejected() from exc
            return ProbeHttpResponse(status_code=int(exc.code))
        except (socket.timeout, TimeoutError) as exc:
            raise ProbeTimeout() from exc
        except ssl.SSLError as exc:
            raise ProbeConnectionError("tls_error") from exc
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", None)
            if isinstance(reason, (socket.timeout, TimeoutError)):
                raise ProbeTimeout() from exc
            if isinstance(reason, ssl.SSLError):
                raise ProbeConnectionError("tls_error") from exc
            raise ProbeConnectionError() from exc
        except ProbeTransportError:
            raise
        except OSError as exc:
            raise ProbeConnectionError("connection_error") from exc


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)


def _digest(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(dict(payload)).encode("utf-8")).hexdigest()


def _normalize_host(host: str) -> str:
    return (host or "").strip().lower().rstrip(".")


def _parse_allowed_hosts(raw: str | Iterable[str] | None) -> frozenset[str]:
    if raw is None:
        return frozenset()
    entries = raw.split(",") if isinstance(raw, str) else list(raw)
    normalized: set[str] = set()
    for entry in entries:
        value = str(entry).strip().lower()
        if not value:
            continue
        if "://" in value:
            value = urllib.parse.urlsplit(value).netloc
        normalized.add(value.rstrip("."))
    return frozenset(normalized)


def _host_is_loopback(host: str) -> bool:
    normalized = _normalize_host(host)
    if normalized in LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def _host_port(parsed: urllib.parse.SplitResult) -> tuple[str, int | None]:
    host = _normalize_host(parsed.hostname or "")
    try:
        port = parsed.port
    except ValueError:
        port = -1
    return host, port


def _host_allowed(host: str, port: int | None, allowed_hosts: frozenset[str]) -> bool:
    if host in allowed_hosts:
        return True
    if port is not None and f"{host}:{port}" in allowed_hosts:
        return True
    return False


def _netloc(host: str, port: int | None) -> str:
    rendered = f"[{host}]" if ":" in host else host
    if port is not None:
        rendered = f"{rendered}:{port}"
    return rendered


def _redacted_endpoint(base_url: str | None, path: str | None) -> str | None:
    if not base_url:
        return None
    try:
        parsed = urllib.parse.urlsplit(base_url)
    except ValueError:
        return None
    if not parsed.scheme or not parsed.hostname:
        return None
    host, port = _host_port(parsed)
    if port == -1:
        return None
    base_path = parsed.path.rstrip("/")
    target_path = f"{base_path}/{(path or '').lstrip('/')}" if path else base_path
    return urllib.parse.urlunsplit(
        (parsed.scheme.lower(), _netloc(host, port), target_path or "/", "", "")
    )


def _build_target_url(
    base_url: str,
    path: str,
    *,
    allow_insecure: bool,
    allowed_hosts: frozenset[str],
) -> str:
    try:
        parsed = urllib.parse.urlsplit(base_url)
    except ValueError as exc:
        raise ProbeValidationError("invalid_url") from exc
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"https", "http"}:
        raise ProbeValidationError("invalid_scheme")
    if parsed.username or parsed.password:
        raise ProbeValidationError("credentials_in_url")
    if parsed.fragment:
        raise ProbeValidationError("url_fragment_denied")
    if parsed.query:
        raise ProbeValidationError("url_query_denied")
    host, port = _host_port(parsed)
    if not host or port == -1:
        raise ProbeValidationError("invalid_url_host")
    if scheme == "http":
        if not allow_insecure:
            raise ProbeValidationError("insecure_scheme_denied")
        if not _host_is_loopback(host):
            raise ProbeValidationError("insecure_host_denied")
    if not allowed_hosts:
        raise ProbeValidationError("host_allowlist_not_configured")
    if not _host_allowed(host, port, allowed_hosts):
        raise ProbeValidationError("host_not_allowlisted")
    base_path = parsed.path.rstrip("/")
    full_path = f"{base_path}/{path.lstrip('/')}" if base_path else "/" + path.lstrip("/")
    return urllib.parse.urlunsplit((scheme, _netloc(host, port), full_path, "", ""))


def _classify_status(status_code: int) -> tuple[str, str]:
    if 200 <= status_code < 300:
        return STATUS_PASS, "http_2xx"
    if status_code in (401, 403):
        return STATUS_BLOCKED, "http_authentication_required"
    if status_code == 429:
        return STATUS_BLOCKED, "http_rate_limited"
    return STATUS_FAIL, f"http_status_{status_code}"


class SubsystemIntegrationAdapter:
    """Bounded read-only probes over an explicit registry of KDO targets."""

    def __init__(
        self,
        *,
        configurations: Iterable[TargetConfiguration],
        environment: str,
        allow_insecure: bool = False,
        allowed_hosts: Iterable[str] = (),
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        transport: ProbeTransport | None = None,
    ) -> None:
        self.configurations = tuple(configurations)
        self.environment = environment
        self.allow_insecure = bool(
            allow_insecure and environment in NON_PRODUCTION_ENVIRONMENTS
        )
        self.allowed_hosts = _parse_allowed_hosts(allowed_hosts)
        self.timeout_seconds = _clamp_timeout(timeout_seconds)
        self.max_response_bytes = _clamp_max_bytes(max_response_bytes)
        self.transport: ProbeTransport = transport or UrllibProbeTransport()

    @classmethod
    def from_environment(
        cls,
        *,
        environment: str,
        transport: ProbeTransport | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> "SubsystemIntegrationAdapter":
        env = environ if environ is not None else os.environ
        allow_insecure = _env_flag(env.get(ALLOW_INSECURE_ENV, ""))
        allowed_hosts = _parse_allowed_hosts(env.get(ALLOWED_HOSTS_ENV, ""))
        timeout_seconds = _clamp_timeout(env.get(TIMEOUT_ENV, DEFAULT_TIMEOUT_SECONDS))
        max_response_bytes = _clamp_max_bytes(
            env.get(MAX_RESPONSE_BYTES_ENV, DEFAULT_MAX_RESPONSE_BYTES)
        )
        configurations: list[TargetConfiguration] = []
        for target in SUBSYSTEM_TARGETS:
            base_url = (env.get(f"{target.env_prefix}_URL", "") or "").strip() or None
            bearer_token = (
                env.get(f"{target.env_prefix}_BEARER_TOKEN", "") or ""
            ).strip() or None
            if not target.probe_supported:
                reason = target.unsupported_reason or "probe_not_supported"
            elif not base_url:
                reason = "target_url_not_configured"
            else:
                reason = "configured"
            configurations.append(
                TargetConfiguration(
                    target=target,
                    base_url=base_url,
                    bearer_token=bearer_token,
                    config_reason=reason,
                )
            )
        return cls(
            configurations=configurations,
            environment=environment,
            allow_insecure=allow_insecure,
            allowed_hosts=allowed_hosts,
            timeout_seconds=timeout_seconds,
            max_response_bytes=max_response_bytes,
            transport=transport,
        )

    def describe_targets(self) -> dict[str, Any]:
        targets = [configuration.to_public_dict() for configuration in self.configurations]
        return {
            "scope": "live_subsystem_read_only_probes",
            "included_in_local_certification": False,
            "read_only": True,
            "mutating_methods": [],
            "environment": self.environment,
            "allow_insecure": self.allow_insecure,
            "host_allowlist_configured": bool(self.allowed_hosts),
            "timeout_seconds": self.timeout_seconds,
            "max_response_bytes": self.max_response_bytes,
            "targets": targets,
            "configured_count": sum(1 for item in targets if item["configured"]),
            "not_configured_count": sum(1 for item in targets if not item["configured"]),
            "end_to_end_verified": False,
            "note": (
                "Configured targets are probed on demand. A local run without "
                "configuration does not verify live KDO subsystems."
            ),
        }

    def configuration_summary(self) -> dict[str, Any]:
        configured = [
            configuration.target.target_id
            for configuration in self.configurations
            if configuration.configured
        ]
        not_configured = [
            configuration.target.target_id
            for configuration in self.configurations
            if not configuration.configured
        ]
        return {
            "targets_total": len(self.configurations),
            "configured": configured,
            "not_configured": not_configured,
            "host_allowlist_configured": bool(self.allowed_hosts),
            "allow_insecure": self.allow_insecure,
            "network_probe_performed": False,
        }

    def probe_all(self) -> dict[str, Any]:
        results = [self._probe(configuration) for configuration in self.configurations]
        summary = {status: 0 for status in VALID_STATUSES}
        for result in results:
            summary[result["status"]] = summary.get(result["status"], 0) + 1
        summary["total"] = len(results)
        return {
            "scope": "live_subsystem_read_only_probes",
            "included_in_local_certification": False,
            "read_only": True,
            "mutating_methods": [],
            "environment": self.environment,
            "generated_at": _now_iso(),
            "targets": results,
            "summary": summary,
            "configured_count": sum(1 for item in results if item["configured"]),
            "not_configured_count": sum(1 for item in results if not item["configured"]),
            "end_to_end_verified": False,
            "boundaries": [
                "Only bounded HTTP GET/HEAD probes are performed.",
                "Redirects are rejected and response bodies are never returned.",
                "Targets, paths and hosts come from operator configuration, not callers.",
                "Missing configuration is reported as NOT_CONFIGURED, never as PASS.",
            ],
        }

    def _probe(self, configuration: TargetConfiguration) -> dict[str, Any]:
        target = configuration.target
        if not target.probe_supported:
            return self._result(
                configuration,
                status=STATUS_NOT_TESTED,
                reason=target.unsupported_reason or "probe_not_supported",
            )
        if not configuration.configured or not configuration.base_url:
            return self._result(
                configuration,
                status=STATUS_NOT_CONFIGURED,
                reason="target_url_not_configured",
            )
        try:
            url = _build_target_url(
                configuration.base_url,
                target.path or "/",
                allow_insecure=self.allow_insecure,
                allowed_hosts=self.allowed_hosts,
            )
        except ProbeValidationError as exc:
            return self._result(
                configuration,
                status=STATUS_BLOCKED,
                reason=exc.reason,
            )

        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        }
        if configuration.bearer_token:
            headers["Authorization"] = f"Bearer {configuration.bearer_token}"

        started = time.monotonic()
        try:
            response = self.transport.request(
                target.method,
                url,
                headers,
                self.timeout_seconds,
                self.max_response_bytes,
            )
        except ProbeTimeout:
            return self._result(
                configuration,
                status=STATUS_INCONCLUSIVE,
                reason="timeout",
                endpoint=_redacted_endpoint(configuration.base_url, target.path),
                latency_ms=_elapsed_ms(started),
            )
        except ProbeRedirectRejected:
            return self._result(
                configuration,
                status=STATUS_FAIL,
                reason="redirect_rejected",
                endpoint=_redacted_endpoint(configuration.base_url, target.path),
                latency_ms=_elapsed_ms(started),
            )
        except ProbeResponseTooLarge:
            return self._result(
                configuration,
                status=STATUS_FAIL,
                reason="response_too_large",
                endpoint=_redacted_endpoint(configuration.base_url, target.path),
                latency_ms=_elapsed_ms(started),
            )
        except ProbeValidationError as exc:
            return self._result(
                configuration,
                status=STATUS_BLOCKED,
                reason=exc.reason,
            )
        except ProbeTransportError as exc:
            return self._result(
                configuration,
                status=STATUS_INCONCLUSIVE,
                reason=exc.reason,
                endpoint=_redacted_endpoint(configuration.base_url, target.path),
                latency_ms=_elapsed_ms(started),
            )

        latency_ms = _elapsed_ms(started)
        status, reason = _classify_status(int(response.status_code))
        return self._result(
            configuration,
            status=status,
            reason=reason,
            endpoint=_redacted_endpoint(configuration.base_url, target.path),
            http_status=int(response.status_code),
            latency_ms=latency_ms,
        )

    def _result(
        self,
        configuration: TargetConfiguration,
        *,
        status: str,
        reason: str,
        endpoint: str | None = None,
        http_status: int | None = None,
        latency_ms: int | None = None,
    ) -> dict[str, Any]:
        if status not in VALID_STATUSES:
            raise IntegrationConfigError(f"invalid_status:{status}")
        result: dict[str, Any] = {
            "target_id": configuration.target.target_id,
            "name": configuration.target.display_name,
            "status": status,
            "reason": reason,
            "method": configuration.target.method,
            "endpoint": endpoint,
            "http_status": http_status,
            "latency_ms": latency_ms,
            "checked_at": _now_iso(),
            "configured": configuration.configured,
            "documented_source": configuration.target.documented_source,
        }
        result["evidence_digest"] = _digest(result)
        return result


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


def _env_flag(value: str) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _clamp_timeout(value: Any) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_SECONDS
    if parsed <= 0:
        return DEFAULT_TIMEOUT_SECONDS
    return min(parsed, MAX_TIMEOUT_SECONDS)


def _clamp_max_bytes(value: Any) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return DEFAULT_MAX_RESPONSE_BYTES
    if parsed <= 0:
        return DEFAULT_MAX_RESPONSE_BYTES
    return min(parsed, MAX_MAX_RESPONSE_BYTES)


__all__ = [
    "ALLOWED_METHODS",
    "ALLOWED_HOSTS_ENV",
    "ALLOW_INSECURE_ENV",
    "MAX_RESPONSE_BYTES_ENV",
    "NON_PRODUCTION_ENVIRONMENTS",
    "SAFE_HEADER_ALLOWLIST",
    "STATUS_BLOCKED",
    "STATUS_FAIL",
    "STATUS_INCONCLUSIVE",
    "STATUS_NOT_CONFIGURED",
    "STATUS_NOT_TESTED",
    "STATUS_PASS",
    "SUBSYSTEM_TARGETS",
    "SubsystemIntegrationAdapter",
    "SubsystemTarget",
    "TIMEOUT_ENV",
    "TARGETS_BY_ID",
    "TargetConfiguration",
    "VALID_STATUSES",
    "ProbeConnectionError",
    "ProbeHttpResponse",
    "ProbeRedirectRejected",
    "ProbeResponseTooLarge",
    "ProbeTimeout",
    "ProbeTransport",
    "ProbeTransportError",
    "ProbeValidationError",
    "UrllibProbeTransport",
]
