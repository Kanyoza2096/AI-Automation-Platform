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
import http.client
import ipaddress
import json
import os
import socket
import ssl
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping, Protocol

STATUS_PASS = "PASS"  # nosec B105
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
ALLOW_PRIVATE_ENV = "KDO_SYSTEM_TESTING_TARGET_ALLOW_PRIVATE"
TIMEOUT_ENV = "KDO_SYSTEM_TESTING_TARGET_TIMEOUT_SECONDS"
MAX_RESPONSE_BYTES_ENV = "KDO_SYSTEM_TESTING_TARGET_MAX_RESPONSE_BYTES"

DEFAULT_TIMEOUT_SECONDS = 3.0
MAX_TIMEOUT_SECONDS = 10.0
DEFAULT_MAX_RESPONSE_BYTES = 64 * 1024
MAX_MAX_RESPONSE_BYTES = 1024 * 1024
DEFAULT_PORTS = {"http": 80, "https": 443}
METADATA_ADDRESSES = frozenset(
    {
        ipaddress.ip_address("169.254.169.254"),
        ipaddress.ip_address("169.254.170.2"),
        ipaddress.ip_address("fd00:ec2::254"),
    }
)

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
        address: str | None = None,
    ) -> ProbeHttpResponse: ...


Resolver = Callable[[str, int | None], list[str]]


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """HTTP connection pinned to a pre-validated IP address."""

    def __init__(self, host: str, port: int | None = None, *, address: str, **kwargs: Any) -> None:
        self._pinned_address = address
        super().__init__(host, port, **kwargs)

    def connect(self) -> None:
        self.sock = socket.create_connection((self._pinned_address, self.port), self.timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection pinned to an IP while keeping hostname SNI and cert checks."""

    def __init__(
        self,
        host: str,
        port: int | None = None,
        *,
        address: str,
        context: ssl.SSLContext,
        **kwargs: Any,
    ) -> None:
        self._pinned_address = address
        self._pinned_context = context
        super().__init__(host, port, context=context, **kwargs)

    def connect(self) -> None:
        sock = socket.create_connection((self._pinned_address, self.port), self.timeout)
        self.sock = self._pinned_context.wrap_socket(sock, server_hostname=self.host)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


class UrllibProbeTransport:
    """Default transport: bounded GET/HEAD over a pinned, validated address.

    The adapter resolves and validates the destination, then passes the chosen
    IP here. The connection goes to that IP while the Host header and TLS SNI
    use the original hostname, so a DNS answer cannot change between the safety
    check and the connect.
    """

    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        timeout: float,
        max_bytes: int,
        address: str | None = None,
    ) -> ProbeHttpResponse:
        if method not in ALLOWED_METHODS:
            raise ProbeValidationError("method_not_allowed")
        if not address:
            raise ProbeValidationError("resolved_address_required")
        parsed = urllib.parse.urlsplit(url)
        scheme = (parsed.scheme or "").lower()
        host = parsed.hostname or ""
        try:
            port = parsed.port
        except ValueError as exc:
            raise ProbeValidationError("invalid_url_host") from exc
        port = port or DEFAULT_PORTS.get(scheme)
        if not host or port is None:
            raise ProbeValidationError("invalid_url_host")
        path = urllib.parse.urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
        safe_headers = {
            key: value for key, value in headers.items() if key.lower() in SAFE_HEADER_ALLOWLIST
        }
        context = ssl.create_default_context()
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        if scheme == "https":
            connection: http.client.HTTPConnection = _PinnedHTTPSConnection(
                host, port, address=address, context=context, timeout=timeout
            )
        elif scheme == "http":
            connection = _PinnedHTTPConnection(host, port, address=address, timeout=timeout)
        else:
            raise ProbeValidationError("invalid_scheme")
        try:
            connection.request(method, path, headers=safe_headers)
            response = connection.getresponse()
            status = int(response.status)
            if 300 <= status < 400:
                raise ProbeRedirectRejected()
            if method == "GET":
                body = response.read(max_bytes + 1)
                if len(body) > max_bytes:
                    raise ProbeResponseTooLarge()
            return ProbeHttpResponse(status_code=status)
        except (socket.timeout, TimeoutError) as exc:
            raise ProbeTimeout() from exc
        except ssl.SSLError as exc:
            raise ProbeConnectionError("tls_error") from exc
        except (http.client.HTTPException, OSError) as exc:
            raise ProbeConnectionError("connection_error") from exc
        finally:
            connection.close()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)


def _digest(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(dict(payload)).encode("utf-8")).hexdigest()


def _normalize_host(host: str) -> str:
    value = (host or "").strip().lower().rstrip(".")
    if not value:
        return ""
    if ":" in value:
        return value
    try:
        return value.encode("idna").decode("ascii")
    except UnicodeError:
        return value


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
        normalized.add(_normalize_allowlist_entry(value))
    return frozenset(item for item in normalized if item)


def _normalize_allowlist_entry(value: str) -> str:
    """Normalize host or host:port, including bracketed IPv6 literals."""
    value = value.strip().lower()
    if not value:
        return ""
    if value.startswith("["):
        host, _, remainder = value[1:].partition("]")
        host = _normalize_host(host)
        port = remainder[1:] if remainder.startswith(":") else ""
        return f"{host}:{port}" if port else host
    if value.count(":") == 1:
        host, port = value.split(":", 1)
        host = _normalize_host(host)
        return f"{host}:{port}" if port else host
    return _normalize_host(value)


def _effective_port(scheme: str, port: int | None) -> int | None:
    return port if port is not None else DEFAULT_PORTS.get((scheme or "").lower())


def _host_allowed(host: str, port: int | None, allowed_hosts: frozenset[str]) -> bool:
    host = _normalize_host(host)
    if host in allowed_hosts:
        return True
    if port is not None and f"{host}:{port}" in allowed_hosts:
        return True
    return False


def _system_resolver(host: str, port: int | None) -> list[str]:
    infos = socket.getaddrinfo(host, port or 443, type=socket.SOCK_STREAM)
    addresses: list[str] = []
    for info in infos:
        address = str(info[4][0]).split("%")[0]
        if address not in addresses:
            addresses.append(address)
    return addresses


def _validate_resolved_addresses(
    addresses: Iterable[str],
    *,
    allow_private: bool,
    allow_loopback: bool,
) -> str | None:
    """Reject resolved addresses that cross the probe network boundary.

    Link-local, metadata, multicast, reserved and unspecified addresses are
    never permitted. Private and loopback addresses require an explicit
    operator opt-in.
    """
    seen = False
    for raw in addresses:
        seen = True
        try:
            address = ipaddress.ip_address(str(raw).split("%")[0])
        except ValueError:
            return "invalid_resolved_address"
        if address.version == 6 and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        if address in METADATA_ADDRESSES:
            return "metadata_address_denied"
        if address.is_link_local:
            return "link_local_address_denied"
        if address.is_multicast:
            return "multicast_address_denied"
        if address.is_unspecified:
            return "unspecified_address_denied"
        if address.is_reserved:
            return "reserved_address_denied"
        if address.is_loopback:
            if not allow_loopback:
                return "loopback_address_denied"
            continue
        if address.is_private and not allow_private:
            return "private_address_denied"
    return None if seen else "dns_resolution_failed"


def _host_is_loopback(host: str) -> bool:
    normalized = _normalize_host(host)
    if normalized in LOOPBACK_HOSTS:
        return True
    try:
        address = ipaddress.ip_address(normalized)
    except ValueError:
        return False
    if address.version == 6 and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address.is_loopback


def _host_port(parsed: urllib.parse.SplitResult) -> tuple[str, int | None]:
    host = _normalize_host(parsed.hostname or "")
    try:
        port = parsed.port
    except ValueError:
        port = -1
    return host, port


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
    effective_port = _effective_port(scheme, port)
    if not _host_allowed(host, effective_port, allowed_hosts):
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
        resolver: "Resolver | None" = None,
        allow_private_targets: bool = False,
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
        self.resolver: Resolver = resolver or _system_resolver
        self.allow_private_targets = bool(allow_private_targets)

    @classmethod
    def from_environment(
        cls,
        *,
        environment: str,
        transport: ProbeTransport | None = None,
        environ: Mapping[str, str] | None = None,
        resolver: Resolver | None = None,
    ) -> "SubsystemIntegrationAdapter":
        env = environ if environ is not None else os.environ
        allow_insecure = _env_flag(env.get(ALLOW_INSECURE_ENV, ""))
        allow_private = _env_flag(env.get(ALLOW_PRIVATE_ENV, ""))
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
            resolver=resolver,
            allow_private_targets=allow_private,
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
            "allow_private_targets": self.allow_private_targets,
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
            "allow_private_targets": self.allow_private_targets,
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
                "Resolved addresses are validated and the connection is pinned to the checked IP.",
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

        parsed = urllib.parse.urlsplit(url)
        host, port = _host_port(parsed)
        if port == -1:
            return self._result(
                configuration, status=STATUS_BLOCKED, reason="invalid_url_host"
            )
        effective_port = _effective_port(parsed.scheme, port)
        try:
            addresses = self.resolver(host, effective_port)
        except (socket.gaierror, OSError):
            return self._result(
                configuration,
                status=STATUS_INCONCLUSIVE,
                reason="dns_resolution_failed",
                endpoint=_redacted_endpoint(configuration.base_url, target.path),
            )
        resolution_reason = _validate_resolved_addresses(
            addresses,
            allow_private=self.allow_private_targets,
            allow_loopback=self.allow_insecure,
        )
        if resolution_reason:
            return self._result(
                configuration,
                status=STATUS_BLOCKED,
                reason=resolution_reason,
                endpoint=_redacted_endpoint(configuration.base_url, target.path),
            )
        pinned_address = addresses[0]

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
                address=pinned_address,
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
    "ALLOW_PRIVATE_ENV",
    "MAX_RESPONSE_BYTES_ENV",
    "METADATA_ADDRESSES",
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
