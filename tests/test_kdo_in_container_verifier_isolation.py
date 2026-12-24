from __future__ import annotations

import base64
import sys

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services import kdo_process_launcher
from services.verification import process_launcher
from services.verification import proxy as verification_proxy
from services.verification.runtime import (
    DPOP_REDIS_TOKEN_ENV,
    VerificationRuntimeConfigurationError,
)


def _valid_verifier_config() -> dict[str, str]:
    seed = base64.b64encode(b"s" * 32).decode("ascii")
    public_key = base64.urlsafe_b64encode(b"p" * 32).decode("ascii").rstrip("=")
    return {
        "KDO_VERIFICATION_VERIFIER_ID": "kdo-verifier",
        "KDO_VERIFICATION_SIGNING_KEY_ID": "kdo-verifier",
        "KDO_VERIFICATION_SIGNING_PRIVATE_KEY_B64": seed,
        "KDO_VERIFICATION_DATABASE_URL": "postgresql://verifier:secret@db.example/kdo",
        "KDO_VERIFICATION_DIRECTOR_SERVICE_ID": "kdo-director-agent",
        "KDO_VERIFICATION_PUBLIC_ORIGIN": "https://kdo.example.com",
        "KDO_VERIFICATION_DIRECTOR_WORKLOAD_ISSUER": "kdo-director",
        "KDO_VERIFICATION_DIRECTOR_WORKLOAD_AUDIENCE": "kdo-verifier",
        "KDO_VERIFICATION_DIRECTOR_WORKLOAD_PUBLIC_KEY_B64URL": public_key,
        "KDO_VERIFICATION_DIRECTOR_WORKLOAD_KEY_ID": "director-key-1",
        "KDO_VERIFICATION_REGISTRY_READ_DATABASE_URL": "postgresql://registry_reader:secret@db.example/kdo",
        "KDO_VERIFICATION_DPOP_REDIS_URL": "https://redis.example",
        DPOP_REDIS_TOKEN_ENV: "upstash-test-token",
    }


def _capture_launch(monkeypatch):
    captured: dict[str, object] = {}
    monkeypatch.setattr(kdo_process_launcher.os, "geteuid", lambda: 0)
    monkeypatch.setattr(kdo_process_launcher.os, "setgroups", lambda groups: captured.setdefault("groups", groups))
    monkeypatch.setattr(kdo_process_launcher.os, "setgid", lambda gid: captured.setdefault("gid", gid))
    monkeypatch.setattr(kdo_process_launcher.os, "setuid", lambda uid: captured.setdefault("uid", uid))
    monkeypatch.setattr(kdo_process_launcher.os, "chdir", lambda path: captured.setdefault("cwd", path))
    monkeypatch.setattr(
        kdo_process_launcher.os,
        "execvpe",
        lambda executable, args, env: captured.update(executable=executable, args=args, env=env),
    )
    return captured


def test_web_launcher_inherits_verifier_environment_from_process(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["kdo_process_launcher", "web"])
    captured = _capture_launch(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", "postgresql://app/db")
    monkeypatch.setenv("PORT", "10000")
    for key, value in _valid_verifier_config().items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("PYTHONPATH", "/app/attacker-controlled")
    monkeypatch.setenv("PYTHONHOME", "/app/attacker-controlled")

    kdo_process_launcher.main()

    env = captured["env"]
    assert captured["uid"] == 1000
    assert captured["gid"] == 1002
    assert captured["groups"] == []
    assert captured["cwd"] == "/app"
    assert env["DATABASE_URL"] == "postgresql://app/db"
    # Verifier configuration now arrives exactly like the rest of the backend.
    for key, value in _valid_verifier_config().items():
        assert env[key] == value
    assert "PYTHONPATH" not in env
    assert "PYTHONHOME" not in env


def test_web_launcher_adds_reviewer_caller_when_verifier_configured(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["kdo_process_launcher", "web"])
    captured = _capture_launch(monkeypatch)
    monkeypatch.setenv("PORT", "10000")
    monkeypatch.setenv("LLM_ALLOWED_CALLERS", "content,director")
    monkeypatch.setenv("KDO_VERIFICATION_VERIFIER_ID", "kdo-verifier")

    kdo_process_launcher.main()

    assert captured["env"]["LLM_ALLOWED_CALLERS"] == (
        "content,director,verification_reviewer"
    )


def test_web_launcher_without_verifier_config_leaves_caller_policy(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["kdo_process_launcher", "web"])
    captured = _capture_launch(monkeypatch)
    monkeypatch.setenv("PORT", "10000")
    monkeypatch.setenv("LLM_ALLOWED_CALLERS", "content,director")
    monkeypatch.delenv("KDO_VERIFICATION_VERIFIER_ID", raising=False)

    kdo_process_launcher.main()

    assert captured["env"]["LLM_ALLOWED_CALLERS"] == "content,director"


def test_verifier_env_config_accepts_strict_complete_configuration():
    loaded = process_launcher._load_config(_valid_verifier_config())

    assert set(loaded) == set(_valid_verifier_config())
    assert loaded["KDO_VERIFICATION_PUBLIC_ORIGIN"] == "https://kdo.example.com"
    assert loaded[DPOP_REDIS_TOKEN_ENV] == "upstash-test-token"


def test_verifier_env_config_rejects_missing_required_key():
    config = _valid_verifier_config()
    config.pop("KDO_VERIFICATION_SIGNING_PRIVATE_KEY_B64")

    with pytest.raises(VerificationRuntimeConfigurationError) as excinfo:
        process_launcher._load_config(config)

    assert "KDO_VERIFICATION_SIGNING_PRIVATE_KEY_B64" in excinfo.value.missing


def test_verifier_child_environment_is_minimal(monkeypatch):
    monkeypatch.setenv("NVIDIA_NIM_API_KEY", "reviewer-provider-key")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "reviewer-fallback-key")
    monkeypatch.setenv("DATABASE_URL", "unrelated-app-database")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "unrelated-service-role")
    monkeypatch.setenv("KDO_VERIFICATION_DATABASE_URL", "must-not-come-from-parent")
    config = _valid_verifier_config()

    child = process_launcher._child_environment(config)

    assert child["KDO_VERIFICATION_DATABASE_URL"] == config["KDO_VERIFICATION_DATABASE_URL"]
    assert child["NVIDIA_NIM_API_KEY"] == "reviewer-provider-key"
    assert child["CLOUDFLARE_API_TOKEN"] == "reviewer-fallback-key"
    assert child["LLM_ALLOWED_CALLERS"] == "verification_reviewer"
    assert child["PORT"] == "10001"
    assert child["KDO_VERIFICATION_BIND_HOST"] == "127.0.0.1"
    assert child["PYTHONPATH"] == "/opt/kdo-supervisor"
    assert "DATABASE_URL" not in child
    assert "SUPABASE_SERVICE_ROLE_KEY" not in child
    assert "KDO_VERIFICATION_SIGNING_PRIVATE_KEY_B64" in child


def test_verification_proxy_forwards_only_dpop_credentials(monkeypatch):
    captured = {}

    class FakeResponse:
        status_code = 201
        content = b'{"status":"accepted"}'
        headers = {"content-type": "application/json; charset=utf-8"}

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            captured["client_options"] = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def request(self, method, url, **kwargs):
            captured.update(method=method, url=url, **kwargs)
            return FakeResponse()

    monkeypatch.setattr(verification_proxy.httpx, "AsyncClient", FakeAsyncClient)
    app = FastAPI()
    verification_proxy.register_verification_proxy(app)

    with TestClient(app) as client:
        response = client.post(
            "/internal/verification/workspaces/ws-1/missions/m-1/tasks/t-1",
            headers={
                "Authorization": "Bearer token",
                "DPoP": "signed-proof",
                "Content-Type": "application/json",
                "X-Untrusted-Header": "must-not-forward",
            },
            json={"verification_id": "v-1"},
        )

    assert response.status_code == 201
    assert captured["url"] == (
        "http://127.0.0.1:10001/internal/verification/"
        "workspaces/ws-1/missions/m-1/tasks/t-1"
    )
    assert captured["headers"]["authorization"] == "Bearer token"
    assert captured["headers"]["dpop"] == "signed-proof"
    assert "x-untrusted-header" not in captured["headers"]
    assert captured["client_options"]["follow_redirects"] is False
    assert captured["client_options"]["trust_env"] is False


def test_engineering_worker_uses_its_own_uid_and_cannot_write_app_code(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["kdo_process_launcher", "worker"])
    captured = _capture_launch(monkeypatch)
    monkeypatch.setenv("KDO_VERIFICATION_SIGNING_PRIVATE_KEY_B64", "must-not-reach-worker")
    monkeypatch.setenv("PYTHONPATH", "/app/attacker-controlled")

    kdo_process_launcher.main()

    assert captured["uid"] == 1003
    assert captured["gid"] == 1002
    assert captured["groups"] == []
    assert captured["cwd"] == "/app"
    assert captured["env"]["HOME"] == "/home/kdo-worker"
    assert "PYTHONPATH" not in captured["env"]
    assert not any(key.startswith("KDO_VERIFICATION_") for key in captured["env"])


def test_verifier_diagnostics_report_safe_validation_categories():
    missing = VerificationRuntimeConfigurationError(missing=["KDO_VERIFICATION_VERIFIER_ID"])
    reason = process_launcher._safe_validation_reason(missing)
    assert reason == "runtime_config_invalid missing_keys=KDO_VERIFICATION_VERIFIER_ID"

    generic = process_launcher._safe_validation_reason(ValueError("postgresql://user:pass@db"))
    assert generic == "configuration_invalid"
    assert "postgresql://" not in generic
