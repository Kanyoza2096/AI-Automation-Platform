"""Mock-based tests for the read-only KDO subsystem integration adapter."""
from __future__ import annotations

import json
import socket

import pytest

from services.kdo_system_testing_engine import (
    MODE_READ_ONLY,
    KdoSystemTestingEngine,
    TestingPrincipal,
)
from services.kdo_system_testing_integrations import (
    ALLOWED_METHODS,
    STATUS_BLOCKED,
    STATUS_FAIL,
    STATUS_INCONCLUSIVE,
    STATUS_NOT_CONFIGURED,
    STATUS_NOT_TESTED,
    STATUS_PASS,
    SUBSYSTEM_TARGETS,
    TARGETS_BY_ID,
    VALID_STATUSES,
    ProbeConnectionError,
    ProbeHttpResponse,
    ProbeRedirectRejected,
    ProbeResponseTooLarge,
    ProbeTimeout,
    ProbeValidationError,
    SubsystemIntegrationAdapter,
    TargetConfiguration,
    UrllibProbeTransport,
    _host_allowed,
    _parse_allowed_hosts,
    _validate_resolved_addresses,
)

SECRET = "super-secret-token-value-do-not-leak"


class FakeTransport:
    def __init__(self, *, status: int = 200, error: Exception | None = None) -> None:
        self.status = status
        self.error = error
        self.calls: list[dict] = []

    def request(self, method, url, headers, timeout, max_bytes, address=None):
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers),
                "timeout": timeout,
                "max_bytes": max_bytes,
                "address": address,
            }
        )
        if self.error is not None:
            raise self.error
        return ProbeHttpResponse(status_code=self.status)


def public_resolver(host, port):
    return ["127.0.0.1"] if host == "localhost" else ["93.184.216.34"]


def config(target_id, url, *, token=None, reason="configured"):
    return TargetConfiguration(
        target=TARGETS_BY_ID[target_id],
        base_url=url,
        bearer_token=token,
        config_reason=reason,
    )


def make_adapter(
    configurations,
    *,
    transport=None,
    environment="staging",
    allow_insecure=False,
    allowed_hosts=("api.example.test",),
    resolver=public_resolver,
    allow_private_targets=False,
):
    return SubsystemIntegrationAdapter(
        configurations=configurations,
        environment=environment,
        allow_insecure=allow_insecure,
        allowed_hosts=allowed_hosts,
        timeout_seconds=1.5,
        max_response_bytes=2048,
        transport=transport,
        resolver=resolver,
        allow_private_targets=allow_private_targets,
    )


def test_healthy_target_passes_with_bounded_metadata():
    transport = FakeTransport(status=200)
    adapter = make_adapter(
        [config("backend_api", "https://api.example.test")], transport=transport
    )
    result = adapter.probe_all()

    target = result["targets"][0]
    assert target["status"] == STATUS_PASS
    assert target["reason"] == "http_2xx"
    assert target["http_status"] == 200
    assert target["method"] == "GET"
    assert target["endpoint"] == "https://api.example.test/health/live"
    assert isinstance(target["latency_ms"], int)
    assert len(target["evidence_digest"]) == 64
    assert "body" not in target
    assert transport.calls[0]["url"] == "https://api.example.test/health/live"
    assert transport.calls[0]["timeout"] == 1.5
    assert transport.calls[0]["max_bytes"] == 2048
    assert result["end_to_end_verified"] is False
    assert result["included_in_local_certification"] is False


def test_unhealthy_http_status_fails():
    transport = FakeTransport(status=503)
    adapter = make_adapter(
        [config("backend_api", "https://api.example.test")], transport=transport
    )
    target = adapter.probe_all()["targets"][0]
    assert target["status"] == STATUS_FAIL
    assert target["reason"] == "http_status_503"
    assert target["http_status"] == 503


@pytest.mark.parametrize("status", [401, 403, 429])
def test_auth_and_rate_limit_are_blocked(status):
    transport = FakeTransport(status=status)
    adapter = make_adapter(
        [config("command_center", "https://api.example.test")], transport=transport
    )
    target = adapter.probe_all()["targets"][0]
    assert target["status"] == STATUS_BLOCKED


def test_timeout_is_inconclusive():
    transport = FakeTransport(error=ProbeTimeout())
    adapter = make_adapter(
        [config("backend_api", "https://api.example.test")], transport=transport
    )
    target = adapter.probe_all()["targets"][0]
    assert target["status"] == STATUS_INCONCLUSIVE
    assert target["reason"] == "timeout"


def test_connection_error_is_inconclusive():
    transport = FakeTransport(error=ProbeConnectionError())
    adapter = make_adapter(
        [config("backend_api", "https://api.example.test")], transport=transport
    )
    target = adapter.probe_all()["targets"][0]
    assert target["status"] == STATUS_INCONCLUSIVE
    assert target["reason"] == "connection_error"


def test_invalid_scheme_is_blocked_before_transport():
    transport = FakeTransport(status=200)
    adapter = make_adapter(
        [config("backend_api", "ftp://api.example.test")], transport=transport
    )
    target = adapter.probe_all()["targets"][0]
    assert target["status"] == STATUS_BLOCKED
    assert target["reason"] == "invalid_scheme"
    assert transport.calls == []


def test_unapproved_host_is_blocked_before_transport():
    transport = FakeTransport(status=200)
    adapter = make_adapter(
        [config("backend_api", "https://evil.example.test")],
        transport=transport,
        allowed_hosts=("api.example.test",),
    )
    target = adapter.probe_all()["targets"][0]
    assert target["status"] == STATUS_BLOCKED
    assert target["reason"] == "host_not_allowlisted"
    assert transport.calls == []


def test_missing_host_allowlist_blocks_probe():
    transport = FakeTransport(status=200)
    adapter = make_adapter(
        [config("backend_api", "https://api.example.test")],
        transport=transport,
        allowed_hosts=(),
    )
    target = adapter.probe_all()["targets"][0]
    assert target["status"] == STATUS_BLOCKED
    assert target["reason"] == "host_allowlist_not_configured"
    assert transport.calls == []


def test_redirect_is_rejected():
    transport = FakeTransport(error=ProbeRedirectRejected())
    adapter = make_adapter(
        [config("backend_api", "https://api.example.test")], transport=transport
    )
    target = adapter.probe_all()["targets"][0]
    assert target["status"] == STATUS_FAIL
    assert target["reason"] == "redirect_rejected"


def test_oversized_response_is_rejected():
    transport = FakeTransport(error=ProbeResponseTooLarge())
    adapter = make_adapter(
        [config("backend_api", "https://api.example.test")], transport=transport
    )
    target = adapter.probe_all()["targets"][0]
    assert target["status"] == STATUS_FAIL
    assert target["reason"] == "response_too_large"


def test_credentials_in_url_are_rejected():
    transport = FakeTransport(status=200)
    adapter = make_adapter(
        [config("backend_api", "https://user:pass@api.example.test")],
        transport=transport,
    )
    target = adapter.probe_all()["targets"][0]
    assert target["status"] == STATUS_BLOCKED
    assert target["reason"] == "credentials_in_url"
    assert transport.calls == []


def test_missing_configuration_is_not_a_pass():
    adapter = SubsystemIntegrationAdapter.from_environment(
        environment="staging", environ={}, transport=FakeTransport(status=200)
    )
    result = adapter.probe_all()
    by_id = {item["target_id"]: item for item in result["targets"]}

    assert by_id["backend_api"]["status"] == STATUS_NOT_CONFIGURED
    assert by_id["command_center"]["status"] == STATUS_NOT_CONFIGURED
    assert by_id["director"]["status"] == STATUS_NOT_TESTED
    assert by_id["kcpg_gateway"]["status"] == STATUS_NOT_TESTED
    assert by_id["supabase"]["status"] == STATUS_NOT_TESTED
    assert result["summary"][STATUS_PASS] == 0
    assert result["configured_count"] == 0
    assert result["not_configured_count"] == len(SUBSYSTEM_TARGETS)
    assert result["end_to_end_verified"] is False


def test_from_environment_reads_operator_config_without_leaking_secret():
    env = {
        "KDO_SYSTEM_TESTING_TARGET_BACKEND_API_URL": "https://api.example.test",
        "KDO_SYSTEM_TESTING_TARGET_BACKEND_API_BEARER_TOKEN": SECRET,
        "KDO_SYSTEM_TESTING_TARGET_ALLOWED_HOSTS": "api.example.test",
    }
    transport = FakeTransport(status=200)
    adapter = SubsystemIntegrationAdapter.from_environment(
        environment="staging", environ=env, transport=transport, resolver=public_resolver
    )
    described = adapter.describe_targets()
    backend = next(t for t in described["targets"] if t["target_id"] == "backend_api")
    assert backend["configured"] is True
    assert backend["auth_configured"] is True
    assert backend["endpoint"] == "https://api.example.test/health/live"

    result = adapter.probe_all()
    assert result["targets"][0]["status"] == STATUS_PASS
    assert transport.calls[0]["headers"]["Authorization"] == f"Bearer {SECRET}"
    assert SECRET not in json.dumps(result, sort_keys=True)
    assert SECRET not in json.dumps(described, sort_keys=True)
    assert SECRET not in json.dumps(adapter.configuration_summary(), sort_keys=True)


def test_only_get_and_head_are_possible():
    assert ALLOWED_METHODS == frozenset({"GET", "HEAD"})
    for target in SUBSYSTEM_TARGETS:
        assert target.method in ALLOWED_METHODS

    transport = FakeTransport(status=200)
    adapter = make_adapter(
        [
            config("backend_api", "https://api.example.test"),
            config("command_center", "https://api.example.test"),
        ],
        transport=transport,
    )
    adapter.probe_all()
    assert transport.calls
    assert {call["method"] for call in transport.calls} <= {"GET", "HEAD"}

    forbidden = [
        name
        for name in dir(adapter)
        if name.lower() in {"post", "put", "patch", "delete", "execute", "mutate", "write"}
    ]
    assert forbidden == []


def test_transport_rejects_mutating_method_without_network():
    with pytest.raises(ProbeValidationError):
        UrllibProbeTransport().request(
            "POST", "https://api.example.test/health/live", {}, 1.0, 1024
        )


def test_http_is_only_allowed_for_loopback_in_local_mode():
    loopback = make_adapter(
        [config("backend_api", "http://localhost:8000")],
        transport=FakeTransport(status=200),
        allow_insecure=True,
        allowed_hosts=("localhost",),
    )
    assert loopback.probe_all()["targets"][0]["status"] == STATUS_PASS

    non_loopback = make_adapter(
        [config("backend_api", "http://api.example.test")],
        transport=FakeTransport(status=200),
        allow_insecure=True,
    )
    target = non_loopback.probe_all()["targets"][0]
    assert target["status"] == STATUS_BLOCKED
    assert target["reason"] == "insecure_host_denied"

    production = make_adapter(
        [config("backend_api", "http://localhost:8000")],
        transport=FakeTransport(status=200),
        allow_insecure=True,
        environment="production",
        allowed_hosts=("localhost",),
    )
    target = production.probe_all()["targets"][0]
    assert target["status"] == STATUS_BLOCKED
    assert target["reason"] == "insecure_scheme_denied"


def test_no_external_network_call_in_unit_tests(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("external network call attempted")

    monkeypatch.setattr("urllib.request.OpenerDirector.open", forbidden)
    monkeypatch.setattr("socket.create_connection", forbidden)

    transport = FakeTransport(status=200)
    adapter = make_adapter(
        [config("backend_api", "https://api.example.test")], transport=transport
    )
    assert adapter.probe_all()["targets"][0]["status"] == STATUS_PASS

    offline = SubsystemIntegrationAdapter.from_environment(
        environment="staging", environ={}, transport=transport
    )
    offline.probe_all()


def test_all_statuses_are_valid():
    transport = FakeTransport(status=200)
    adapter = make_adapter(
        [config("backend_api", "https://api.example.test")], transport=transport
    )
    for target in adapter.probe_all()["targets"]:
        assert target["status"] in VALID_STATUSES


def test_engine_integration_probes_are_read_only_and_separate(tmp_path):
    transport = FakeTransport(status=200)
    adapter = make_adapter(
        [config("backend_api", "https://api.example.test")], transport=transport
    )
    engine = KdoSystemTestingEngine(
        db_path=str(tmp_path / "engine.db"),
        environment="staging",
        allow_mutation=False,
        sandbox_root=str(tmp_path / "sandbox"),
        integration_adapter=adapter,
        durable_persistence=True,
    )
    principal = TestingPrincipal("tenant-1", "ws-1", "operator@example.test", "operator")
    try:
        before = engine.evidence.head(tenant_id="tenant-1", workspace_id="ws-1")
        catalog = engine.catalog()
        assert catalog["total"] == 31
        assert catalog["integrations"]["included_in_local_certification"] is False

        probes = engine.run_integration_probes(principal)
        after = engine.evidence.head(tenant_id="tenant-1", workspace_id="ws-1")
        assert before == after
        assert probes["targets"][0]["status"] == STATUS_PASS

        manifest = engine.certify(principal)
        assert manifest["live_integrations_verified"] is False
        assert manifest["integration_scope"] == "not_verified_by_local_certification"
        assert manifest["subsystem_integrations"]["included_in_local_certification"] is False
        assert any("not part of this certification" in item for item in manifest["honest_boundaries"])
        assert manifest["mode"] == MODE_READ_ONLY
    finally:
        engine.close()


def test_mcp_tool_exposes_no_caller_supplied_target():
    from services.kdo_system_testing_mcp_adapter import MCP_TOOLS

    tool = next(t for t in MCP_TOOLS if t["name"] == "kdo_testing_integration_probes")
    assert tool["inputSchema"]["properties"] == {}
    assert tool["inputSchema"]["additionalProperties"] is False
    assert tool["annotations"]["readOnlyHint"] is True
    assert tool["annotations"]["openWorldHint"] is True


def test_allowlist_normalizes_ipv6_trailing_dot_idna_and_default_port():
    hosts = _parse_allowed_hosts(
        "[::1]:8080, API.Example.Test., b\u00fccher.example, https://api.example.test:8443/path"
    )
    assert "::1:8080" in hosts
    assert "api.example.test" in hosts
    assert "xn--bcher-kva.example" in hosts
    assert "api.example.test:8443" in hosts

    assert _host_allowed("::1", 8080, hosts) is True
    assert _host_allowed("::1", 9090, hosts) is False
    assert _host_allowed("API.EXAMPLE.TEST.", 443, hosts) is True
    assert _host_allowed("api.example.test", 8443, hosts) is True
    assert _host_allowed("api.example.test", 443, frozenset({"api.example.test:443"})) is True


def test_private_address_is_blocked_by_default_and_requires_operator_opt_in():
    transport = FakeTransport(status=200)
    blocked = make_adapter(
        [config("backend_api", "https://api.example.test")],
        transport=transport,
        resolver=lambda host, port: ["10.1.2.3"],
    ).probe_all()["targets"][0]
    assert blocked["status"] == STATUS_BLOCKED
    assert blocked["reason"] == "private_address_denied"
    assert transport.calls == []

    allowed = make_adapter(
        [config("backend_api", "https://api.example.test")],
        transport=FakeTransport(status=200),
        resolver=lambda host, port: ["10.1.2.3"],
        allow_private_targets=True,
    ).probe_all()["targets"][0]
    assert allowed["status"] == STATUS_PASS


def test_metadata_and_link_local_addresses_are_always_blocked():
    metadata = make_adapter(
        [config("backend_api", "https://api.example.test")],
        transport=FakeTransport(status=200),
        resolver=lambda host, port: ["169.254.169.254"],
        allow_private_targets=True,
    ).probe_all()["targets"][0]
    assert metadata["status"] == STATUS_BLOCKED
    assert metadata["reason"] == "metadata_address_denied"

    ipv6_metadata = make_adapter(
        [config("backend_api", "https://api.example.test")],
        transport=FakeTransport(status=200),
        resolver=lambda host, port: ["fd00:ec2::254"],
        allow_private_targets=True,
    ).probe_all()["targets"][0]
    assert ipv6_metadata["status"] == STATUS_BLOCKED
    assert ipv6_metadata["reason"] == "metadata_address_denied"

    link_local = make_adapter(
        [config("backend_api", "https://api.example.test")],
        transport=FakeTransport(status=200),
        resolver=lambda host, port: ["fe80::1"],
        allow_private_targets=True,
    ).probe_all()["targets"][0]
    assert link_local["status"] == STATUS_BLOCKED
    assert link_local["reason"] == "link_local_address_denied"


@pytest.mark.parametrize(
    "address,reason",
    [
        ("224.0.0.1", "multicast_address_denied"),
        ("0.0.0.0", "unspecified_address_denied"),
        ("240.0.0.1", "reserved_address_denied"),
        ("::ffff:127.0.0.1", "loopback_address_denied"),
        ("127.0.0.1", "loopback_address_denied"),
        ("not-an-ip", "invalid_resolved_address"),
    ],
)
def test_unsafe_resolved_addresses_are_rejected(address, reason):
    assert (
        _validate_resolved_addresses([address], allow_private=True, allow_loopback=False)
        == reason
    )


def test_empty_resolution_is_rejected():
    assert (
        _validate_resolved_addresses([], allow_private=False, allow_loopback=False)
        == "dns_resolution_failed"
    )


def test_dns_failure_is_inconclusive_not_a_pass():
    def failing(host, port):
        raise socket.gaierror("nxdomain")

    target = make_adapter(
        [config("backend_api", "https://api.example.test")],
        transport=FakeTransport(status=200),
        resolver=failing,
    ).probe_all()["targets"][0]
    assert target["status"] == STATUS_INCONCLUSIVE
    assert target["reason"] == "dns_resolution_failed"


def test_connection_is_pinned_to_the_validated_address():
    transport = FakeTransport(status=200)
    make_adapter(
        [config("backend_api", "https://api.example.test")], transport=transport
    ).probe_all()
    assert transport.calls[0]["address"] == "93.184.216.34"


def test_transport_requires_a_pinned_address_without_network():
    with pytest.raises(ProbeValidationError, match="resolved_address_required"):
        UrllibProbeTransport().request(
            "GET", "https://api.example.test/health/live", {}, 1.0, 1024
        )
