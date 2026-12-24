"""Sanitized classification of verification readiness probe failures.

Readiness probes fail closed, and their exception text must never be forwarded
to a health response or a log line: driver errors routinely embed DSNs, role
names, hostnames, query parameters and credentials. This module reduces an
exception to a small, stable vocabulary plus - only when the database driver
exposes it - the SQLSTATE class and code.

Nothing else is read from the exception. The classification is a hint for an
operator, not a root-cause proof: no single category is strong enough to
declare why a check failed, and the absence of a category detail never changes
the fail-closed result.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from .db_boundary import WorkspaceDatabaseBoundaryError

logger = logging.getLogger(__name__)

# Stable, non-sensitive reason codes. Adding a code is safe; renaming one is a
# breaking change for operators who alert on these values.
CONNECTION_FAILED = "connection_failed"
AUTHENTICATION_FAILED = "authentication_failed"
ROLE_BOUNDARY_FAILED = "role_boundary_failed"
WORKSPACE_BINDING_FAILED = "workspace_binding_failed"
SCHEMA_MISSING = "schema_missing"
POLICY_MISSING = "policy_missing"
PERMISSION_DENIED = "permission_denied"
TIMEOUT = "timeout"
UNEXPECTED = "unexpected"

REASON_CODES = frozenset({
    CONNECTION_FAILED,
    AUTHENTICATION_FAILED,
    ROLE_BOUNDARY_FAILED,
    WORKSPACE_BINDING_FAILED,
    SCHEMA_MISSING,
    POLICY_MISSING,
    PERMISSION_DENIED,
    TIMEOUT,
    UNEXPECTED,
})

_SQLSTATE_PATTERN = re.compile(r"^[0-9A-Z]{5}$")
_ERROR_CLASS_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_AUTHENTICATION_CLASS = "28"
_CONNECTION_CLASS = "08"
_SCHEMA_CODES = frozenset({"42P01", "42703", "3D000"})
_PERMISSION_CODES = frozenset({"42501"})
_TIMEOUT_CODES = frozenset({"57014"})
_CONNECTION_EXCEPTION_TYPES = frozenset({"OperationalError", "InterfaceError"})
# redis and requests timeouts subclass their own bases, not builtin TimeoutError.
_TIMEOUT_EXCEPTION_TYPES = frozenset({"TimeoutError", "Timeout", "ConnectTimeout"})


class DatabaseReadinessError(RuntimeError):
    """A database probe reached a definite negative conclusion of its own.

    The message stays human-readable for local runs; classification uses the
    typed ``reason_code`` so the message is never inspected, logged or returned.
    """

    reason_code = UNEXPECTED


class WorkspaceBindingNotSingle(DatabaseReadinessError):
    """The login is not bound to exactly one enabled workspace."""

    reason_code = WORKSPACE_BINDING_FAILED


class WorkspaceTableNotFenced(DatabaseReadinessError):
    """A source table is missing its workspace-fenced RLS policy."""

    reason_code = POLICY_MISSING


@dataclass(frozen=True)
class ProbeFailure:
    """A public-safe projection of one failed readiness probe."""

    reason_code: str
    exception_type: str
    sqlstate_class: str | None = None
    sqlstate_code: str | None = None
    http_status: int | None = None

    def public_dict(self) -> dict[str, str]:
        safe_error_class = (
            self.exception_type
            if _ERROR_CLASS_PATTERN.fullmatch(self.exception_type)
            else "Exception"
        )
        public = {
            "reason_code": self.reason_code,
            "error_class": safe_error_class,
        }
        if self.http_status is not None:
            public["http_status"] = str(self.http_status)
        if self.sqlstate_class:
            public["sqlstate_class"] = self.sqlstate_class
        if self.sqlstate_code:
            public["sqlstate_code"] = self.sqlstate_code
        return public


def _sqlstate(exc: BaseException) -> str | None:
    """Return a validated SQLSTATE from the exception or its cause chain."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        for attribute in ("sqlstate", "pgcode"):
            value = getattr(current, attribute, None)
            if isinstance(value, str):
                candidate = value.strip().upper()
                if _SQLSTATE_PATTERN.match(candidate):
                    return candidate
        current = current.__cause__ or current.__context__
    return None


def _http_status(exc: BaseException) -> int | None:
    """Return only a validated HTTP status attribute from an exception chain."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        for attribute in ("status_code", "http_status"):
            try:
                value = getattr(current, attribute, None)
            except Exception:
                value = None
            if type(value) is int and 100 <= value <= 599:
                return value
        current = current.__cause__ or current.__context__
    return None


def _reason_from_sqlstate(code: str) -> str:
    if code[:2] == _AUTHENTICATION_CLASS:
        return AUTHENTICATION_FAILED
    if code in _PERMISSION_CODES:
        return PERMISSION_DENIED
    if code in _SCHEMA_CODES or code[:2] == "3F":
        return SCHEMA_MISSING
    if code in _TIMEOUT_CODES:
        return TIMEOUT
    if code[:2] == _CONNECTION_CLASS:
        return CONNECTION_FAILED
    return UNEXPECTED


def classify_probe_failure(exc: BaseException) -> ProbeFailure:
    """Reduce an exception to a stable public-safe failure record.

    Only controlled facts are used: the exception type name, a typed
    ``reason_code`` from this package, and a validated SQLSTATE. The exception
    message is never read, so a DSN or credential inside it cannot leak.
    """
    exception_type = type(exc).__name__
    code = _sqlstate(exc)
    sqlstate_class = code[:2] if code else None
    http_status = _http_status(exc)

    if isinstance(exc, WorkspaceDatabaseBoundaryError):
        # Raised only by the least-privilege role assertion on the readiness path.
        reason_code = ROLE_BOUNDARY_FAILED
    elif isinstance(exc, DatabaseReadinessError):
        reason_code = exc.reason_code
    elif code:
        reason_code = _reason_from_sqlstate(code)
    elif isinstance(exc, TimeoutError) or exception_type in _TIMEOUT_EXCEPTION_TYPES:
        reason_code = TIMEOUT
    elif exception_type in _CONNECTION_EXCEPTION_TYPES:
        reason_code = CONNECTION_FAILED
    else:
        reason_code = UNEXPECTED

    return ProbeFailure(
        reason_code=reason_code,
        exception_type=exception_type,
        sqlstate_class=sqlstate_class,
        sqlstate_code=code,
        http_status=http_status,
    )


def log_probe_failure(probe: str, failure: ProbeFailure) -> None:
    """Log one failing readiness probe without any exception content.

    The category, probe name and SQLSTATE are controlled values. The exception
    object is deliberately not attached: ``exc_info`` would render the message
    and its arguments into the log stream. The structured fields carry a stable
    event category and no request/mission correlation.
    """
    logger.warning(
        "verification_readiness_check_unavailable probe=%s reason_code=%s "
        "sqlstate_class=%s sqlstate_code=%s exception_type=%s http_status=%s",
        probe,
        failure.reason_code,
        failure.sqlstate_class or "-",
        failure.sqlstate_code or "-",
        failure.exception_type,
        failure.http_status or "-",
        extra={
            "event": "verification_readiness_check_unavailable",
            "check": probe,
            "reason_code": failure.reason_code,
            "sqlstate_class": failure.sqlstate_class,
            "sqlstate_code": failure.sqlstate_code,
            "error_class": failure.exception_type,
            "http_status": failure.http_status,
        },
    )


__all__ = [
    "AUTHENTICATION_FAILED",
    "CONNECTION_FAILED",
    "DatabaseReadinessError",
    "PERMISSION_DENIED",
    "POLICY_MISSING",
    "ProbeFailure",
    "REASON_CODES",
    "ROLE_BOUNDARY_FAILED",
    "SCHEMA_MISSING",
    "TIMEOUT",
    "UNEXPECTED",
    "WORKSPACE_BINDING_FAILED",
    "WorkspaceBindingNotSingle",
    "WorkspaceTableNotFenced",
    "classify_probe_failure",
    "log_probe_failure",
]
