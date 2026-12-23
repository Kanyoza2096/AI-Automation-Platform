"""Isolation guard for the local KDO development/simulation stack.

The local stack must never talk to a remote database, a real Supabase project,
or a live social/publishing provider. This module is the single place that
decides whether an environment is provably local, and it fails closed: anything
it cannot prove safe is rejected.

It is used by the local stack scripts and by regression tests. It never reads
secrets from disk; callers pass an environment mapping (usually ``os.environ``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Mapping, Optional
from urllib.parse import unquote, urlparse

# Hosts that can only resolve to a throwaway local resource. The compose
# service names are added because the app runs *inside* the compose network
# where the database is reachable as ``db`` and the REST shim as ``rest-shim``.
LOCAL_HOSTS = frozenset(
    {
        "127.0.0.1",
        "::1",
        "localhost",
        "db",
        "rest",
        "rest-shim",
    }
)

# Database names the stack may use. A name ending in ``_local``/``_test`` is
# clearly disposable; the two explicit names mirror the compose default and the
# colony test harness.
LOCAL_DB_NAMES = frozenset({"kdo_local", "wave-tests"})
LOCAL_DB_SUFFIXES = ("_local", "_test")

# Dummy credentials the template ships with. A real token will not match these
# and is treated as a violation.
DUMMY_PAGE_TOKENS = frozenset({"local-dummy-page-token", "0"}
                             )
DUMMY_KEYS = frozenset({"local-anon-dummy", "local-service-role-dummy"})

_PRODUCTION_ENVIRONMENTS = frozenset({"production", "prod", "staging", "stage"})


class EnvironmentViolation(RuntimeError):
    """Raised when an environment is not provably local-only."""

    def __init__(self, violations: Iterable[str]) -> None:
        self.violations = tuple(violations)
        super().__init__(
            "refusing to run: environment is not local-only: "
            + ", ".join(self.violations)
        )


@dataclass
class IsolationReport:
    violations: list[str] = field(default_factory=list)
    checked: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.violations


def _host_from_netloc(netloc: str) -> str:
    host = (netloc or "").rsplit("@", 1)[-1]
    if host.startswith("["):  # bracketed IPv6
        return host[1:].split("]", 1)[0].lower()
    return host.split(":", 1)[0].lower()


def local_database_target(dsn: Optional[str]) -> Optional[dict[str, object]]:
    """Return connect kwargs for a provably-local database, else ``None``.

    Mirrors the strictness of the repo's disposable-DSN test guard: URI form
    only, no query/fragment/params, loopback or compose-service host, and a
    database name that is clearly disposable.
    """
    if not dsn:
        return None
    try:
        parsed = urlparse(dsn)
    except ValueError:
        return None
    if parsed.scheme not in {"postgres", "postgresql"}:
        return None
    if parsed.params or parsed.query or parsed.fragment:
        return None
    host = (parsed.hostname or "").lower()
    if host not in LOCAL_HOSTS:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    dbname = parsed.path.lstrip("/")
    if not dbname or "/" in dbname:
        return None
    lowered = dbname.lower()
    if lowered not in LOCAL_DB_NAMES and not lowered.endswith(LOCAL_DB_SUFFIXES):
        return None
    parts: dict[str, object] = {"host": host, "dbname": dbname, "connect_timeout": 10}
    if port is not None:
        parts["port"] = port
    if parsed.username:
        parts["user"] = unquote(parsed.username)
    if parsed.password is not None:
        parts["password"] = unquote(parsed.password)
    return parts


def local_supabase_url(url: Optional[str]) -> Optional[str]:
    """Return the URL if it is a loopback/compose-only Supabase emulation."""
    if not url:
        return None
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"}:
        return None
    if parsed.username or parsed.password:
        return None
    host = _host_from_netloc(parsed.netloc)
    if host not in LOCAL_HOSTS:
        return None
    # A real project URL is *.supabase.co / *.supabase.in; the host allowlist
    # already excludes them, but keep the explicit refusal for clarity.
    if host.endswith("supabase.co") or host.endswith("supabase.in"):
        return None
    return url


def _looks_like_real_facebook_token(value: str) -> bool:
    token = (value or "").strip()
    if not token or token in DUMMY_PAGE_TOKENS:
        return False
    # Real Graph page tokens are long; anything materially non-dummy is a risk.
    return len(token) > 24


def collect_violations(env: Mapping[str, str]) -> list[str]:
    """Return every way ``env`` fails to be a local-only environment."""
    violations: list[str] = []

    environment = (env.get("ENVIRONMENT") or "").strip().lower()
    if environment in _PRODUCTION_ENVIRONMENTS:
        violations.append(f"ENVIRONMENT={environment} is not local")

    for var in ("DATABASE_URL", "SUPABASE_DB_URL"):
        value = env.get(var)
        if value and local_database_target(value) is None:
            violations.append(f"{var} does not point at a local disposable database")

    supabase_url = env.get("SUPABASE_URL")
    if supabase_url and local_supabase_url(supabase_url) is None:
        violations.append("SUPABASE_URL is not a local Supabase emulation")

    for var in ("SUPABASE_ANON_KEY", "SUPABASE_SERVICE_ROLE_KEY"):
        value = (env.get(var) or "").strip()
        if value and value not in DUMMY_KEYS:
            # A copied real Supabase key must never be used against local PG,
            # and the presence of one suggests the file was not isolated.
            violations.append(f"{var} is not the local dummy key")

    if _looks_like_real_facebook_token(env.get("PAGE_ACCESS_TOKEN", "")):
        violations.append("PAGE_ACCESS_TOKEN looks like a real credential")

    for var in ("TWITTER_ACCESS_TOKEN", "LINKEDIN_ACCESS_TOKEN", "GEMINI_KEY",
                "CLOUDFLARE_API_TOKEN", "HF_TOKEN"):
        if (env.get(var) or "").strip():
            violations.append(f"{var} must be empty in the local stack")

    return violations


def enforce(env: Mapping[str, str]) -> IsolationReport:
    """Raise :class:`EnvironmentViolation` unless ``env`` is local-only."""
    report = IsolationReport(checked=["ENVIRONMENT", "database", "supabase", "publishing"])
    report.violations = collect_violations(env)
    if report.violations:
        raise EnvironmentViolation(report.violations)
    return report


def require_local_publish_sink(env: Mapping[str, str]) -> None:
    """Refuse to simulate publishing unless the local sink is explicitly armed."""
    violations = collect_violations(env)
    if (env.get("KDO_LOCAL_PUBLISH_SINK") or "").strip() not in {"1", "true", "yes"}:
        violations.append("KDO_LOCAL_PUBLISH_SINK is not enabled")
    if (env.get("KDO_LOCAL_ONLY") or "").strip() not in {"1", "true", "yes"}:
        violations.append("KDO_LOCAL_ONLY is not enabled")
    if violations:
        raise EnvironmentViolation(violations)
