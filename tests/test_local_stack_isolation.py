"""Isolation guard contract for the local KDO stack.

Every rule here exists to stop the local stack from reaching a remote database,
a real Supabase project, or a live social provider. The guard fails closed.
"""
from __future__ import annotations

import pytest

from services import local_environment_guard as guard

LOCAL_ENV = {
    "ENVIRONMENT": "development",
    "DATABASE_URL": "postgresql://postgres:kdo_local_pw@127.0.0.1:5432/kdo_local",
    "SUPABASE_URL": "http://127.0.0.1:8000",
    "SUPABASE_ANON_KEY": "local-anon-dummy",
    "SUPABASE_SERVICE_ROLE_KEY": "local-service-role-dummy",
    "PAGE_ACCESS_TOKEN": "local-dummy-page-token",
    "KDO_LOCAL_ONLY": "1",
    "KDO_LOCAL_PUBLISH_SINK": "1",
}


@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql://u:p@127.0.0.1:5432/kdo_local",
        "postgres://u@localhost:5432/wave_test",
        "postgresql://u@[::1]:5432/chain_test",
        "postgresql://postgres:pw@db:5432/kdo_local",
    ],
)
def test_accepts_local_disposable_database(dsn):
    parts = guard.local_database_target(dsn)
    assert parts is not None
    assert parts["dbname"]


@pytest.mark.parametrize(
    "dsn",
    [
        None,
        "",
        "not a dsn",
        "host=127.0.0.1 dbname=kdo_local",
        "postgresql://user:pw@db.remote.example:5432/kdo_test",
        "postgresql://user:pw@10.0.0.5:5432/kdo_test",
        "postgresql://user:pw@0.0.0.0:5432/kdo_test",
        "postgresql:///kdo_local",
        "postgresql://u:p@127.0.0.1:5432/production",
        "postgresql://u:p@127.0.0.1:5432/kdo_local/extra",
        "postgresql://u:p@127.0.0.1:5432/kdo_local?host=evil.example",
        "sqlite:///kdo_local",
    ],
)
def test_rejects_remote_or_non_disposable_database(dsn):
    assert guard.local_database_target(dsn) is None


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8000",
        "http://rest-shim:8000",
        "https://localhost:54321",
    ],
)
def test_accepts_local_supabase_emulation(url):
    assert guard.local_supabase_url(url) == url


@pytest.mark.parametrize(
    "url",
    [
        None,
        "",
        "https://abcdefgh.supabase.co",
        "https://project.supabase.in",
        "http://10.0.0.9:8000",
        "http://user:pw@127.0.0.1:8000",
        "ftp://127.0.0.1",
    ],
)
def test_rejects_real_or_remote_supabase_url(url):
    assert guard.local_supabase_url(url) is None


def test_local_environment_passes():
    report = guard.enforce(LOCAL_ENV)
    assert report.ok


@pytest.mark.parametrize(
    "override, marker",
    [
        ({"ENVIRONMENT": "production"}, "ENVIRONMENT"),
        ({"DATABASE_URL": "postgresql://u:p@db.prod.example:5432/kdo_local"}, "DATABASE_URL"),
        ({"SUPABASE_URL": "https://real.supabase.co"}, "SUPABASE_URL"),
        ({"SUPABASE_SERVICE_ROLE_KEY": "eyJhbGciOiJIUzI1NiJ9.real.real"}, "SERVICE_ROLE"),
        ({"PAGE_ACCESS_TOKEN": "EAAG" + "x" * 40}, "PAGE_ACCESS_TOKEN"),
        ({"GEMINI_KEY": "AIza-real"}, "GEMINI_KEY"),
        ({"TWITTER_ACCESS_TOKEN": "zzz"}, "TWITTER_ACCESS_TOKEN"),
    ],
)
def test_violations_are_reported(override, marker):
    env = {**LOCAL_ENV, **override}
    violations = guard.collect_violations(env)
    assert violations
    assert any(marker in v for v in violations)
    with pytest.raises(guard.EnvironmentViolation):
        guard.enforce(env)


def test_require_local_publish_sink_needs_both_flags():
    guard.require_local_publish_sink(LOCAL_ENV)
    for flag in ("KDO_LOCAL_ONLY", "KDO_LOCAL_PUBLISH_SINK"):
        env = {**LOCAL_ENV}
        env.pop(flag)
        with pytest.raises(guard.EnvironmentViolation):
            guard.require_local_publish_sink(env)
