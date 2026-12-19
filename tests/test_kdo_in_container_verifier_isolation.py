from __future__ import annotations

import base64
import json
import sys
from types import SimpleNamespace
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services import kdo_process_launcher
from services.verification import process_launcher
from services.verification.runtime import DPOP_REDIS_TOKEN_ENV
from services.verification import proxy as verification_proxy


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


def _mock_root_owned_secret_stat(monkeypatch, secret_file: Path, *, mode=0o600, uid=0, gid=0):
    real_stat = Path.stat

    def fake_stat(path, *args, **kwargs):
        if path == secret_file:
            return SimpleNamespace(
                st_size=len(secret_file.read_bytes()),
                st_mode=mode,
                st_uid=uid,
                st_gid=gid,
            )
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", fake_stat)


def test_app_launcher_drops_verifier_environment_before_exec(monkeypatch):
    captured = {}
    monkeypatch.setattr(sys, "argv", ["kdo_process_launcher", "web"])
    monkeypatch.setattr(kdo_process_launcher.os, "geteuid", lambda: 0)
    monkeypatch.setattr(kdo_process_launcher.os, "setgroups", lambda groups: captured.setdefault("groups", groups))
    monkeypatch.setattr(kdo_process_launcher.os, "setgid", lambda gid: captured.setdefault("gid", gid))
    monkeypatch.setattr(kdo_process_launcher.os, "setuid", lambda uid: captured.setdefault("uid", uid))
    monkeypatch.setattr(kdo_process_launcher.os, "chdir", lambda path: captured.setdefault("cwd", path))
    monkeypatch.setattr(kdo_process_launcher.os, "execvpe", lambda executable, args, env: captured.update(executable=executable, args=args, env=env))
    monkeypatch.setenv("DATABASE_URL", "postgresql://app/db")
    monkeypatch.setenv("KDO_VERIFICATION_SIGNING_PRIVATE_KEY_B64", "must-not-reach-app")
    monkeypatch.setenv("KDO_VERIFICATION_DATABASE_URL", "must-not-reach-app")
    monkeypatch.setenv("PYTHONPATH", "/app/attacker-controlled")
    monkeypatch.setenv("PYTHONHOME", "/app/attacker-controlled")

    kdo_process_launcher.main()

    assert captured["uid"] == 1000
    assert captured["gid"] == 1002
    assert captured["groups"] == []
    assert captured["cwd"] == "/app"
    assert captured["env"]["DATABASE_URL"] == "postgresql://app/db"
    assert "PYTHONPATH" not in captured["env"]
    assert "PYTHONHOME" not in captured["env"]
    assert not any(key.startswith("KDO_VERIFICATION_") for key in captured["env"])


def test_verifier_secret_file_accepts_strict_complete_configuration(monkeypatch, tmp_path: Path):
    secret_file = tmp_path / "kdo-verification.json"
    secret_file.write_text(json.dumps(_valid_verifier_config()), encoding="utf-8")
    monkeypatch.setattr(process_launcher, "SECRET_FILE", secret_file)
    _mock_root_owned_secret_stat(monkeypatch, secret_file)

    loaded = process_launcher._load_config()

    assert set(loaded) == set(_valid_verifier_config())
    assert loaded["KDO_VERIFICATION_PUBLIC_ORIGIN"] == "https://kdo.example.com"
    assert loaded[DPOP_REDIS_TOKEN_ENV] == "upstash-test-token"


def test_verifier_secret_file_rejects_unknown_keys(monkeypatch, tmp_path: Path):
    config = _valid_verifier_config()
    config["SERVICE_ROLE_KEY"] = "must-not-be-accepted"
    secret_file = tmp_path / "kdo-verification.json"
    secret_file.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(process_launcher, "SECRET_FILE", secret_file)
    _mock_root_owned_secret_stat(monkeypatch, secret_file)

    with pytest.raises(ValueError, match="unknown_keys"):
        process_launcher._load_config()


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


@pytest.mark.parametrize(
    "mode,uid,gid",
    [
        (0o644, 0, 0),
        (0o600, 1000, 0),
        (0o600, 0, 1002),
        (0o660, 0, 0),
    ],
)
def test_verifier_secret_file_rejects_app_readable_or_untrusted_ownership(
    monkeypatch, tmp_path: Path, mode, uid, gid
):
    secret_file = tmp_path / "kdo-verification.json"
    secret_file.write_text(json.dumps(_valid_verifier_config()), encoding="utf-8")
    monkeypatch.setattr(process_launcher, "SECRET_FILE", secret_file)
    _mock_root_owned_secret_stat(
        monkeypatch, secret_file, mode=mode, uid=uid, gid=gid
    )

    with pytest.raises(ValueError, match="permissions_invalid"):
        process_launcher._load_config()


def test_engineering_worker_uses_its_own_uid_and_cannot_write_app_code(monkeypatch):
    captured = {}
    monkeypatch.setattr(sys, "argv", ["kdo_process_launcher", "worker"])
    monkeypatch.setattr(kdo_process_launcher.os, "geteuid", lambda: 0)
    monkeypatch.setattr(kdo_process_launcher.os, "setgroups", lambda groups: captured.setdefault("groups", groups))
    monkeypatch.setattr(kdo_process_launcher.os, "setgid", lambda gid: captured.setdefault("gid", gid))
    monkeypatch.setattr(kdo_process_launcher.os, "setuid", lambda uid: captured.setdefault("uid", uid))
    monkeypatch.setattr(kdo_process_launcher.os, "chdir", lambda path: captured.setdefault("cwd", path))
    monkeypatch.setattr(
        kdo_process_launcher.os, "execvpe",
        lambda executable, args, env: captured.update(executable=executable, args=args, env=env),
    )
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


@pytest.mark.parametrize(
    "error,expected",
    [
        (ValueError("verifier_secret_file_permissions_invalid"), "verifier_secret_file_permissions_invalid"),
        (json.JSONDecodeError("bad json", "{}", 1), "json_invalid"),
        (OSError(13, "permission denied"), "file_io_error errno=13"),
    ],
)
def test_verifier_diagnostics_report_safe_validation_categories(error, expected):
    reason = process_launcher._safe_validation_reason(error)
    assert reason == expected
    assert "postgresql://" not in reason
