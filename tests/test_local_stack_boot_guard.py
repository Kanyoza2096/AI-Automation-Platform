"""The local stack must refuse to boot or simulate outside a local environment.

These tests exercise the fail-closed entrypoint as a subprocess (the same way
compose starts the app) and the expanded credential/endpoint surface.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from services import local_environment_guard as guard

ROOT = Path(__file__).resolve().parents[1]
ENTRYPOINT = ROOT / "scripts" / "local_entrypoint.py"


def _base_env() -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "PYTHONPATH": str(ROOT),
        "ENVIRONMENT": "development",
        "KDO_LOCAL_ONLY": "1",
        "SUPABASE_URL": "http://rest-shim:8000",
        "DATABASE_URL": "postgresql://postgres:kdo_local_pw@db:5432/kdo_local",
        "SUPABASE_ANON_KEY": "local-anon-dummy",
        "SUPABASE_SERVICE_ROLE_KEY": "local-service-role-dummy",
        "PAGE_ACCESS_TOKEN": "local-dummy-page-token",
        "GEMINI_KEY": "",
    }


def _run(env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(ENTRYPOINT), "--check-only"],
        env=env,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_entrypoint_boots_on_local_environment():
    result = _run(_base_env())
    assert result.returncode == 0, result.stderr
    assert "preflight OK" in result.stdout


def test_entrypoint_refuses_without_local_flag():
    env = _base_env()
    env.pop("KDO_LOCAL_ONLY")
    result = _run(env)
    assert result.returncode == 3
    assert "REFUSING TO START" in result.stderr
    assert "KDO_LOCAL_ONLY" in result.stderr


def test_entrypoint_refuses_real_model_credential():
    env = _base_env()
    env["OPENAI_API_KEY"] = "sk-live-abcdefghijklmnopqrstuvwxyz"
    result = _run(env)
    assert result.returncode == 3
    assert "OPENAI_API_KEY" in result.stderr


def test_entrypoint_refuses_remote_database():
    env = _base_env()
    env["DATABASE_URL"] = "postgresql://u:p@db.remote.example:5432/kdo_local"
    result = _run(env)
    assert result.returncode == 3
    assert "DATABASE_URL" in result.stderr


def test_entrypoint_refuses_production_environment():
    env = _base_env()
    env["ENVIRONMENT"] = "production"
    result = _run(env)
    assert result.returncode == 3
    assert "ENVIRONMENT" in result.stderr


def test_guard_reviews_every_credential_family():
    representatives = {
        "model_provider": "ANTHROPIC_API_KEY",
        "social_publishing": "TIKTOK_ACCESS_TOKEN",
        "email_messaging": "SENDGRID_API_KEY",
        "external_research": "TAVILY_API_KEY",
        "payments": "STRIPE_SECRET_KEY",
    }
    for family, var in representatives.items():
        env = _base_env()
        env[var] = "real-value-1234567890"
        violations = guard.collect_violations(env)
        assert any(var in v and family in v for v in violations), (family, violations)


def test_guard_accepts_placeholder_credentials():
    env = _base_env()
    for var in ("OPENAI_API_KEY", "SENDGRID_API_KEY", "TWILIO_AUTH_TOKEN"):
        env[var] = f"local-dummy-{var.lower()}"
    assert guard.collect_violations(env) == []


def test_guard_scans_dynamic_dsn_variables():
    env = _base_env()
    env["SOME_REMOTE_DSN"] = "postgresql://u:p@10.0.0.5:5432/prod"
    violations = guard.collect_violations(env)
    assert any("SOME_REMOTE_DSN" in v for v in violations)


def test_guard_rejects_remote_redis():
    env = _base_env()
    env["REDIS_URL"] = "redis://redis.prod.example:6379/0"
    violations = guard.collect_violations(env)
    assert any("REDIS_URL" in v for v in violations)


def test_require_local_boot_returns_report():
    report = guard.require_local_boot(_base_env())
    assert "credentials" in report.checked
