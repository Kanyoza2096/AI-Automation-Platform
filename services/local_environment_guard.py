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
DUMMY_PAGE_TOKENS = frozenset({"local-dummy-page-token", "0"})
DUMMY_KEYS = frozenset({"local-anon-dummy", "local-service-role-dummy"})

# A value is treated as an inert placeholder if it is empty or clearly fake.
_DUMMY_PREFIXES = ("local", "dummy", "fake", "test", "example", "placeholder", "changeme")
_DUMMY_VALUES = frozenset({"", "0", "none", "null", "false", "true"})

_PRODUCTION_ENVIRONMENTS = frozenset({"production", "prod", "staging", "stage"})

# Every credential family KDO can consume. A non-empty, non-placeholder value in
# any of these means the environment is not isolated and must be refused.
CREDENTIAL_FAMILIES: dict[str, tuple[str, ...]] = {
    "model_provider": (
        "OPENAI_API_KEY", "OPENAI_ORG_ID", "ANTHROPIC_API_KEY",
        "GEMINI_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_API_KEY",
        "DEEPSEEK_API_KEY", "MISTRAL_API_KEY", "GROQ_API_KEY", "TOGETHER_API_KEY",
        "COHERE_API_KEY", "REPLICATE_API_TOKEN", "HUGGINGFACE_API_KEY",
        "HF_TOKEN", "HUGGING_FACE_HUB_TOKEN", "AZURE_OPENAI_API_KEY",
        "AZURE_OPENAI_KEY", "AZURE_OPENAI_ENDPOINT", "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "XAI_API_KEY",
        "PERPLEXITY_API_KEY", "FIREWORKS_API_KEY", "OPENROUTER_API_KEY",
        "CEREBRAS_API_KEY", "SAMBANOVA_API_KEY", "VOYAGE_API_KEY", "JINA_API_KEY",
        "CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID", "NVIDIA_API_KEY",
        "NIM_API_KEY", "ANYSCALE_API_KEY", "LEPTON_API_TOKEN",
    ),
    "social_publishing": (
        "PAGE_ACCESS_TOKEN", "FACEBOOK_ACCESS_TOKEN", "FB_ACCESS_TOKEN",
        "INSTAGRAM_ACCESS_TOKEN", "THREADS_ACCESS_TOKEN", "TIKTOK_ACCESS_TOKEN",
        "TIKTOK_CLIENT_KEY", "TIKTOK_CLIENT_SECRET", "YOUTUBE_API_KEY",
        "GOOGLE_OAUTH_CLIENT_SECRET", "PINTEREST_ACCESS_TOKEN",
        "REDDIT_CLIENT_SECRET", "REDDIT_REFRESH_TOKEN", "TELEGRAM_BOT_TOKEN",
        "DISCORD_BOT_TOKEN", "SLACK_BOT_TOKEN", "SLACK_WEBHOOK_URL",
        "TWITTER_ACCESS_TOKEN", "TWITTER_BEARER_TOKEN", "X_ACCESS_TOKEN",
        "LINKEDIN_ACCESS_TOKEN", "MASTODON_ACCESS_TOKEN",
        "APP_SECRET", "VERIFY_TOKEN", "IG_ACCESS_TOKEN",
    ),
    "email_messaging": (
        "SMTP_PASSWORD", "SENDGRID_API_KEY", "MAILGUN_API_KEY", "RESEND_API_KEY",
        "POSTMARK_SERVER_TOKEN", "TWILIO_AUTH_TOKEN", "TWILIO_ACCOUNT_SID",
    ),
    "external_research": (
        "SERPAPI_KEY", "SERPAPI_API_KEY", "TAVILY_API_KEY", "BRAVE_API_KEY",
        "EXA_API_KEY", "BRIGHTDATA_API_TOKEN", "APIFY_TOKEN", "SCRAPINGBEE_API_KEY",
    ),
    "payments": ("STRIPE_SECRET_KEY", "STRIPE_API_KEY", "PAYPAL_CLIENT_SECRET"),
}

# Explicit endpoint variables plus a dynamic scan for the common suffix forms.
_ENDPOINT_VARS = (
    "DATABASE_URL", "SUPABASE_DB_URL", "SUPABASE_POOLER_URL", "POSTGRES_URL",
    "POSTGRES_DSN", "REDIS_URL", "SUPABASE_URL",
)
_ENDPOINT_SUFFIXES = ("_DSN", "_DATABASE_URL", "_DB_URL")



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


def _is_placeholder(value: str) -> bool:
    token = (value or "").strip()
    if token.lower() in _DUMMY_VALUES:
        return True
    if token in DUMMY_PAGE_TOKENS or token in DUMMY_KEYS:
        return True
    return token.lower().startswith(_DUMMY_PREFIXES)


def _endpoint_vars(env: Mapping[str, str]) -> set[str]:
    names = set(_ENDPOINT_VARS)
    for key in env:
        if any(key.upper().endswith(suffix) for suffix in _ENDPOINT_SUFFIXES):
            names.add(key)
    return {name for name in names if (env.get(name) or "").strip()}


def _endpoint_violation(name: str, value: str) -> Optional[str]:
    if _is_placeholder(value):
        return None
    upper = name.upper()
    if "SUPABASE" in upper and "URL" in upper:
        if local_supabase_url(value):
            return None
        return f"{name} is not a local Supabase emulation"
    if upper.startswith("REDIS") or upper.endswith("REDIS_URL"):
        host = _host_from_netloc(urlparse(value).netloc) if "://" in value else ""
        if host in LOCAL_HOSTS:
            return None
        return f"{name} is not a local Redis endpoint"
    if local_database_target(value):
        return None
    return f"{name} does not point at a local disposable database"


def collect_violations(env: Mapping[str, str]) -> list[str]:
    """Return every way ``env`` fails to be a local-only environment."""
    violations: list[str] = []

    environment = (env.get("ENVIRONMENT") or "").strip().lower()
    if environment in _PRODUCTION_ENVIRONMENTS:
        violations.append(f"ENVIRONMENT={environment} is not local")

    for name in sorted(_endpoint_vars(env)):
        reason = _endpoint_violation(name, env.get(name, ""))
        if reason:
            violations.append(reason)

    for var in ("SUPABASE_ANON_KEY", "SUPABASE_SERVICE_ROLE_KEY"):
        value = (env.get(var) or "").strip()
        if value and value not in DUMMY_KEYS and not _is_placeholder(value):
            violations.append(f"{var} is not the local dummy key")

    # Review the whole credential surface, not a single provider family.
    for family, names in CREDENTIAL_FAMILIES.items():
        for var in names:
            value = (env.get(var) or "").strip()
            if value and not _is_placeholder(value):
                violations.append(f"{var} ({family}) looks like a real credential")

    return violations


def enforce(env: Mapping[str, str]) -> IsolationReport:
    """Raise :class:`EnvironmentViolation` unless ``env`` is local-only."""
    report = IsolationReport(
        checked=["ENVIRONMENT", "endpoints", "supabase", "credentials"]
    )
    report.violations = collect_violations(env)
    if report.violations:
        raise EnvironmentViolation(report.violations)
    return report


def require_local_boot(env: Mapping[str, str]) -> IsolationReport:
    """Fail-closed preflight before starting any local API/worker process."""
    report = IsolationReport(
        checked=["ENVIRONMENT", "endpoints", "supabase", "credentials", "local_only"]
    )
    report.violations = collect_violations(env)
    if (env.get("KDO_LOCAL_ONLY") or "").strip() not in {"1", "true", "yes"}:
        report.violations.append("KDO_LOCAL_ONLY is not enabled")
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
