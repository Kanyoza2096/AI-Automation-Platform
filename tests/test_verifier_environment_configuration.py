"""The in-process verifier is configured only from process environment variables.

These tests pin the contract requested by the operator: the verifier consumes the
same ``KDO_VERIFICATION_*`` environment variables as the rest of the backend and
does not read a dedicated JSON secret file. Every failure path stays fail-closed
and never echoes a secret value.
"""
from __future__ import annotations

import base64
import logging
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services import kdo_process_launcher
from services.verification.integration import (
    CONFIGURATION_INVALID,
    NOT_CONFIGURED,
    READY,
    VERIFICATION_ROUTE_PREFIX,
    close_in_process_verification,
    install_in_process_verification,
    load_verification_config,
)
from services.verification.runtime import (
    DATABASE_URL_ENV,
    DIRECTOR_AUDIENCE_ENV,
    DIRECTOR_ISSUER_ENV,
    DIRECTOR_PUBLIC_KEY_ENV,
    DIRECTOR_PUBLIC_KEY_ID_ENV,
    DIRECTOR_SERVICE_ID_ENV,
    DPOP_REDIS_TOKEN_ENV,
    DPOP_REDIS_URL_ENV,
    MAX_CHAIN_RECORDS_ENV,
    PUBLIC_ORIGIN_ENV,
    REGISTRY_READ_URL_ENV,
    REQUIRED_ENVIRONMENT,
    REVIEWER_MAX_TOKENS_ENV,
    SIGNING_KEY_ID_ENV,
    SIGNING_PRIVATE_KEY_ENV,
    VERIFIER_ID_ENV,
    VerificationRuntimeConfig,
    VerificationRuntimeConfigurationError,
)

VERIFIER_ID = "kdo-native-verifier"
DIRECTOR_SERVICE_ID = "kdo-director-service"

EXPECTED_REQUIRED = (
    "KDO_VERIFICATION_VERIFIER_ID",
    "KDO_VERIFICATION_SIGNING_KEY_ID",
    "KDO_VERIFICATION_SIGNING_PRIVATE_KEY_B64",
    "KDO_VERIFICATION_DATABASE_URL",
    "KDO_VERIFICATION_DIRECTOR_SERVICE_ID",
    "KDO_VERIFICATION_PUBLIC_ORIGIN",
    "KDO_VERIFICATION_DIRECTOR_WORKLOAD_ISSUER",
    "KDO_VERIFICATION_DIRECTOR_WORKLOAD_AUDIENCE",
    "KDO_VERIFICATION_DIRECTOR_WORKLOAD_PUBLIC_KEY_B64URL",
    "KDO_VERIFICATION_DIRECTOR_WORKLOAD_KEY_ID",
    "KDO_VERIFICATION_REGISTRY_READ_DATABASE_URL",
    "KDO_VERIFICATION_DPOP_REDIS_URL",
)


def _director_public_key_b64url() -> str:
    raw = Ed25519PrivateKey.generate().public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _valid_environment(**overrides) -> dict[str, str]:
    values = {
        VERIFIER_ID_ENV: VERIFIER_ID,
        SIGNING_KEY_ID_ENV: VERIFIER_ID,
        SIGNING_PRIVATE_KEY_ENV: base64.b64encode(b"s" * 32).decode("ascii"),
        DATABASE_URL_ENV: "postgresql://verifier:secret@db.example/kdo",
        DIRECTOR_SERVICE_ID_ENV: DIRECTOR_SERVICE_ID,
        PUBLIC_ORIGIN_ENV: "https://kdo.example.com",
        DIRECTOR_ISSUER_ENV: "kdo-director",
        DIRECTOR_AUDIENCE_ENV: "kdo-verifier",
        DIRECTOR_PUBLIC_KEY_ENV: _director_public_key_b64url(),
        DIRECTOR_PUBLIC_KEY_ID_ENV: "director-key-1",
        REGISTRY_READ_URL_ENV: "postgresql://registry_reader:secret@db.example/kdo",
        DPOP_REDIS_URL_ENV: "https://redis.example",
        DPOP_REDIS_TOKEN_ENV: "upstash-test-token",
    }
    values.update(overrides)
    return values


class FakeGateway:
    def health(self) -> dict[str, bool]:
        return {"providers_configured": True}

    def caller_allowed(self, caller: str) -> bool:
        return True

    async def complete_async_structured(self, *args, **kwargs):  # pragma: no cover
        raise AssertionError("reviewer must not run in these tests")


def test_required_variable_set_is_exactly_twelve_documented_names():
    assert len(REQUIRED_ENVIRONMENT) == 12
    assert tuple(REQUIRED_ENVIRONMENT) == EXPECTED_REQUIRED


def test_all_required_environment_variables_produce_ready_config():
    config, reason = load_verification_config(_valid_environment())

    assert reason == READY
    assert config is not None
    assert config.verifier_id == VERIFIER_ID
    assert config.expected_director_service_id == DIRECTOR_SERVICE_ID
    assert config.public_origin == "https://kdo.example.com"


@pytest.mark.parametrize("name", REQUIRED_ENVIRONMENT)
def test_missing_each_required_variable_fails_closed(name):
    environ = _valid_environment()
    environ.pop(name)

    config, reason = load_verification_config(environ)

    assert config is None
    assert reason.startswith(CONFIGURATION_INVALID)
    assert name in reason
    with pytest.raises(VerificationRuntimeConfigurationError) as excinfo:
        VerificationRuntimeConfig.from_environment(environ)
    assert name in excinfo.value.missing


@pytest.mark.parametrize(
    "overrides,invalid_name",
    [
        ({SIGNING_PRIVATE_KEY_ENV: "not base64!"}, SIGNING_PRIVATE_KEY_ENV),
        ({SIGNING_PRIVATE_KEY_ENV: base64.b64encode(b"s" * 31).decode("ascii")}, SIGNING_PRIVATE_KEY_ENV),
        ({DIRECTOR_PUBLIC_KEY_ENV: "short"}, DIRECTOR_PUBLIC_KEY_ENV),
        ({PUBLIC_ORIGIN_ENV: "http://kdo.example.com"}, PUBLIC_ORIGIN_ENV),
        ({PUBLIC_ORIGIN_ENV: "https://kdo.example.com/path"}, PUBLIC_ORIGIN_ENV),
        ({SIGNING_KEY_ID_ENV: "different-key-id"}, SIGNING_KEY_ID_ENV),
        ({DATABASE_URL_ENV: "mysql://db.example/kdo"}, DATABASE_URL_ENV),
        ({REGISTRY_READ_URL_ENV: "sqlite:///tmp/registry.db"}, REGISTRY_READ_URL_ENV),
        ({DPOP_REDIS_URL_ENV: "http://redis.example"}, DPOP_REDIS_URL_ENV),
        ({REVIEWER_MAX_TOKENS_ENV: "999999"}, REVIEWER_MAX_TOKENS_ENV),
        ({MAX_CHAIN_RECORDS_ENV: "0"}, MAX_CHAIN_RECORDS_ENV),
    ],
)
def test_malformed_values_are_rejected(overrides, invalid_name):
    with pytest.raises(VerificationRuntimeConfigurationError) as excinfo:
        VerificationRuntimeConfig.from_environment(_valid_environment(**overrides))

    assert invalid_name in excinfo.value.invalid


def test_https_redis_endpoint_requires_token():
    environ = _valid_environment()
    environ.pop(DPOP_REDIS_TOKEN_ENV)

    with pytest.raises(VerificationRuntimeConfigurationError) as excinfo:
        VerificationRuntimeConfig.from_environment(environ)

    assert DPOP_REDIS_TOKEN_ENV in excinfo.value.invalid


def test_redis_scheme_does_not_require_token():
    environ = _valid_environment(**{DPOP_REDIS_URL_ENV: "redis://localhost:6379/0"})
    environ.pop(DPOP_REDIS_TOKEN_ENV)

    config = VerificationRuntimeConfig.from_environment(environ)

    assert config.dpop_redis_token == ""


def test_empty_environment_is_not_configured_not_permitted():
    config, reason = load_verification_config({})

    assert config is None
    assert reason == NOT_CONFIGURED


def test_partial_environment_serves_fail_closed_503():
    app = FastAPI()
    status = install_in_process_verification(
        app, environ={VERIFIER_ID_ENV: "only-one-value"}, gateway=FakeGateway()
    )

    assert status.configured is False
    assert status.reason.startswith(CONFIGURATION_INVALID)
    with TestClient(app) as client:
        response = client.post(
            f"{VERIFICATION_ROUTE_PREFIX}/workspaces/ws/missions/m/tasks/t",
            json={"verification_id": "v-1"},
        )
    assert response.status_code == 503


def test_configuration_errors_never_log_or_report_secret_values(caplog):
    secret = "SUPERSECRET-not-valid-base64"
    environ = _valid_environment(**{SIGNING_PRIVATE_KEY_ENV: secret})

    with caplog.at_level(logging.ERROR):
        config, reason = load_verification_config(environ)

    assert config is None
    assert SIGNING_PRIVATE_KEY_ENV in reason
    assert secret not in reason
    assert secret not in caplog.text


def test_install_with_valid_environment_registers_routes_and_closes_once():
    app = FastAPI()
    status = install_in_process_verification(
        app, environ=_valid_environment(), gateway=FakeGateway()
    )

    assert status.configured is True
    assert app.state.verification_components is not None
    paths = {route.path for route in app.routes}
    assert (
        VERIFICATION_ROUTE_PREFIX + "/workspaces/{workspace_id}/missions/{mission_id}/tasks/{task_id}"
        in paths
    )

    assert close_in_process_verification(app) is True
    assert close_in_process_verification(app) is False
    assert app.state.verification_components is None


def test_explicit_config_callers_keep_working():
    config = VerificationRuntimeConfig.from_environment(_valid_environment())
    app = FastAPI()

    status = install_in_process_verification(app, config=config, gateway=FakeGateway())

    assert status.configured is True
    assert status.signing_key_id == VERIFIER_ID


def test_no_secret_file_reader_remains_in_launchers():
    root = Path(__file__).resolve().parents[1]
    for relative in (
        "services/kdo_process_launcher.py",
        "services/verification/process_launcher.py",
    ):
        source = (root / relative).read_text(encoding="utf-8")
        assert "/etc/secrets" not in source
        assert "SECRET_FILE" not in source
        assert "kdo-verification.json" not in source
    assert not hasattr(kdo_process_launcher, "_verifier_environment")
