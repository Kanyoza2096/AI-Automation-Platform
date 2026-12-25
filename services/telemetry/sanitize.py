"""Redaction and attribute allowlisting for outbound telemetry.

Two separate jobs, deliberately both allowlist-first:

``sanitize_attributes``
    Decides which *attribute keys* may leave the process at all. Anything not
    on the list is dropped, so a future caller cannot accidentally ship tenant
    identifiers, request payloads or credentials by naming a new span
    attribute.

``scrub_text`` / ``scrub_mapping``
    Cleans free-form strings that do reach an exporter (exception messages,
    Sentry event fields). Delegates to the existing platform redactor
    ``core/redaction.py::sanitize_error_message`` first, then applies the few
    patterns telemetry needs beyond it (bare ``key=value`` secrets, long opaque
    blobs). Bounded and fail-closed: unrecognised material is truncated.

The sensitive-key tuple mirrors ``services/director/observability.py`` on
purpose instead of importing it: importing that module pulls in the whole
Director package (``services/director/__init__.py``) and a request-path
telemetry module must stay import-light. ``tests/test_telemetry_sanitize.py``
pins the two lists together so they cannot drift silently.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Final, Iterable, Mapping

REDACTED: Final[str] = "[REDACTED]"
MAX_VALUE_LEN: Final[int] = 160
MAX_ITEMS: Final[int] = 50
MAX_DEPTH: Final[int] = 4
MAX_TEXT_LEN: Final[int] = 512

# The platform already owns a centralized, never-raising, order-sensitive
# redactor (paths, IPs, JWTs, API key prefixes, connection strings, emails).
# Telemetry reuses it rather than maintaining a second implementation; the extra
# rules below only cover what that one deliberately does not.
try:  # pragma: no cover - import failure is only possible on a broken tree
    from core.redaction import sanitize_error_message as _central_redactor
except Exception:  # noqa: BLE001
    _central_redactor: Callable[..., str] | None = None

# Span/resource attributes that may leave the process. Anything else is dropped.
# These are low-cardinality, non-identifying, and describe transport or platform
# internals only. Deliberately absent: tenant/workspace/mission/task ids, user
# identity, peer addresses, user agents, message sizes, payloads.
ATTRIBUTE_ALLOWLIST: Final[frozenset[str]] = frozenset(
    (
        # OTel semantic conventions (HTTP server span).
        "http.request.method",
        "http.route",
        "http.response.status_code",
        "url.scheme",
        "server.address",
        "server.port",
        "network.protocol.version",
        "error.type",
        # KDO-native, already sanitized at the source.
        "kdo.boundary",
        "kdo.correlation_id",
        "kdo.trace_id",
        "kdo.component",
        "kdo.engine_id",
        "kdo.capability",
        "kdo.outcome",
        "kdo.reason_code",
        "kdo.retryable",
        "kdo.duration_ms",
        "kdo.attempt",
        # Service / resource identification.
        "service.name",
        "service.version",
        "service.namespace",
        "deployment.environment.name",
        "deployment.environment",
        "telemetry.sdk.name",
        "telemetry.sdk.language",
        "telemetry.sdk.version",
    )
)

# Substrings that mark a key as sensitive regardless of allowlisting. This is
# the second gate: an allowlisted key is still dropped if it looks sensitive.
# Kept a superset of services/director/observability.py::SENSITIVE_KEY_PARTS.
SENSITIVE_KEY_PARTS: Final[tuple[str, ...]] = (
    "authorization",
    "auth_header",
    "bearer",
    "cookie",
    "token",
    "secret",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "access_key",
    "private_key",
    "session_key",
    "session_id",
    "credential",
    "dsn",
    "connection_string",
    "connstr",
    "signature",
    "oauth",
    "refresh_token",
    "email",
    "phone",
    "ssn",
    "address_line",
    "ip_address",
    "client_ip",
    "remote_addr",
    "prompt",
    "completion",
    "body",
    "payload",
    "content",
    "message_text",
    "user_message",
    "kb_",
    "knowledge_base",
    "post_text",
    "caption",
    "transcript",
)

# Applied *after* the central redactor.
_EXTRA_SCRUB_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    # Bare key=value / key: value secrets that are not inside a URL query string.
    (
        re.compile(
            r"(?i)\b(authorization|cookie|set-cookie|x-api-key|api[-_]?key|apikey|access[-_]?token|"
            r"refresh[-_]?token|id[-_]?token|token|password|passwd|secret|signature|credential|"
            r"client[-_]?secret|session[-_]?id)\b\s*[:=]\s*(\"[^\"]*\"|'[^']*'|[^\s,;&]+)"
        ),
        r"\1=" + REDACTED,
    ),
    # Long opaque blobs (provider keys, base64 payloads) with no known prefix.
    (re.compile(r"\b[A-Za-z0-9+/_\-]{48,}={0,2}"), REDACTED),
)


def is_sensitive_key(name: str) -> bool:
    """True when a key name marks its value as never-exportable."""
    lowered = name.lower()
    return any(part in lowered for part in SENSITIVE_KEY_PARTS)


# Declarative KDO identifier keys. Their values are codes from a closed,
# code-declared set (engine ids, capability names, boundary/outcome codes), so a
# strict machine-code shape is enforced instead of trusting the caller. This is
# what stops `kdo.reason_code="adapter_timeout:<engine>:<task_id>"` from becoming
# a high-cardinality attribute.
_MACHINE_CODE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "kdo.boundary",
        "kdo.component",
        "kdo.engine_id",
        "kdo.capability",
        "kdo.outcome",
        "kdo.reason_code",
    }
)
_MACHINE_CODE_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z][A-Za-z0-9_.]{0,63}$")


def is_safe_machine_code(value: Any) -> bool:
    """True for a bounded declarative code or exception class name (no ids).

    No spaces, colons or hyphens: composed codes such as
    ``adapter_timeout:<engine>:<task_id>`` are refused, which is what keeps a
    task id out of an exported attribute.
    """
    return isinstance(value, str) and bool(_MACHINE_CODE_RE.match(value))


def is_valid_trace_id(value: Any) -> bool:
    """True for a 32-hex-character, non-zero W3C trace id."""
    if not isinstance(value, str) or len(value) != 32:
        return False
    if not all(char in "0123456789abcdefABCDEF" for char in value):
        return False
    return value.strip("0") != ""


MAX_ROUTE_TEMPLATE_LEN: Final[int] = 120

# A route template is a *declared* router path (``/api/v1/missions/{mission_id}``),
# never a request URL. This charset covers what FastAPI/Starlette can declare and
# excludes anything a caller could inject: no query string, no fragment, no
# spaces, no host, no user info.
_ROUTE_TEMPLATE_RE: Final[re.Pattern[str]] = re.compile(r"^/[A-Za-z0-9._~%{}/\-]*$")


def is_safe_route_template(value: Any) -> bool:
    """True when ``value`` can only be a declared route template.

    The only trusted source is the router object attached to the ASGI scope as
    ``scope["route"].path``. This check makes a caller mistake (passing a raw
    path) detectable rather than silently exported.
    """
    if not isinstance(value, str) or not value:
        return False
    if len(value) > MAX_ROUTE_TEMPLATE_LEN:
        return False
    if "?" in value or "#" in value or "//" in value:
        return False
    return bool(_ROUTE_TEMPLATE_RE.match(value))


def sanitize_attributes(attributes: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return only allowlisted, non-sensitive, scalar attributes.

    Dropped: any key outside ``ATTRIBUTE_ALLOWLIST``; any allowlisted key whose
    name still looks sensitive; non-scalar values; strings that are empty after
    scrubbing.
    """
    if not attributes:
        return {}
    clean: dict[str, Any] = {}
    for key, value in attributes.items():
        name = str(key)
        if name not in ATTRIBUTE_ALLOWLIST:
            continue
        if is_sensitive_key(name):
            continue
        if name in _MACHINE_CODE_KEYS and not is_safe_machine_code(value):
            continue
        if isinstance(value, bool):
            clean[name] = value
        elif isinstance(value, (int, float)):
            clean[name] = value
        elif isinstance(value, str):
            text = scrub_text(value, limit=MAX_VALUE_LEN)
            if text:
                clean[name] = text
        # Mappings, lists, bytes and arbitrary objects are never exported.
    return clean


def _coerce_text(value: Any) -> str:
    if value is None:
        return ""
    try:
        return str(value)
    except Exception:  # noqa: BLE001
        return f"<unprintable {type(value).__name__}>"


def scrub_text(value: Any, *, limit: int = MAX_TEXT_LEN) -> str:
    """Redact credentials/PII from a string and hard-truncate it.

    Two passes: the platform redactor first (canonical coverage), then the
    telemetry-only rules. Truncation bounds exporter cost; the redaction passes
    are what remove credentials.
    """
    text = value if isinstance(value, str) else _coerce_text(value)
    if _central_redactor is not None:
        try:
            text = _central_redactor(text, max_len=max(limit, MAX_TEXT_LEN))
        except Exception:  # noqa: BLE001 - redaction must never raise
            pass
    try:
        for pattern, replacement in _EXTRA_SCRUB_RULES:
            text = pattern.sub(replacement, text)
    except Exception:  # noqa: BLE001
        pass
    return text[:limit]


def scrub_mapping(value: Any, *, depth: int = 0) -> Any:
    """Recursively scrub a mapping/list, redacting sensitive keys wholesale."""
    if depth > MAX_DEPTH:
        return "[TRUNCATED]"
    if isinstance(value, Mapping):
        clean: dict[str, Any] = {}
        for key, item in list(value.items())[:MAX_ITEMS]:
            name = str(key)[:128]
            clean[name] = REDACTED if is_sensitive_key(name) else scrub_mapping(item, depth=depth + 1)
        return clean
    if isinstance(value, (list, tuple)):
        return [scrub_mapping(item, depth=depth + 1) for item in list(value)[:MAX_ITEMS]]
    if isinstance(value, str):
        return scrub_text(value)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return scrub_text(repr(value))


def redact_header_map(headers: Iterable[tuple[str, str]]) -> dict[str, str]:
    """Return header names with every value redacted.

    Used to prove a header arrived without shipping its value to an exporter.
    """
    kept: dict[str, str] = {}
    for name, _value in headers:
        kept[str(name).lower()] = REDACTED
    return kept
