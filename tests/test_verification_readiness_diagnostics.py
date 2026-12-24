"""Readiness failure classification must stay non-sensitive and fail closed."""

import asyncio
import json
import logging

import pytest

from services.verification import readiness_diagnostics as diagnostics
from services.verification.db_boundary import WorkspaceDatabaseBoundaryError
from services.verification.readiness_diagnostics import (
    AUTHENTICATION_FAILED,
    CONNECTION_FAILED,
    PERMISSION_DENIED,
    POLICY_MISSING,
    REASON_CODES,
    ROLE_BOUNDARY_FAILED,
    SCHEMA_MISSING,
    TIMEOUT,
    UNEXPECTED,
    WORKSPACE_BINDING_FAILED,
    WorkspaceBindingNotSingle,
    WorkspaceTableNotFenced,
    classify_probe_failure,
)
from services.verification.supervisor_health import InProcessVerificationReadinessProbe

SECRET_DSN = "postgresql://kdo_verification_writer_login:s3cr3t-pw@pooler.db.internal:5432/kdo?sslmode=require"
SECRETS = (
    "s3cr3t-pw",
    "pooler.db.internal",
    "sslmode",
    "kdo_verification_writer_login",
    "postgresql://",
)


class DriverError(Exception):
    """Stand-in for a psycopg driver error, including its SQLSTATE."""

    def __init__(self, message=SECRET_DSN, sqlstate=None, pgcode=None):
        super().__init__(message)
        if sqlstate is not None:
            self.sqlstate = sqlstate
        if pgcode is not None:
            self.pgcode = pgcode


class OperationalError(DriverError):
    pass


class InsufficientPrivilege(DriverError):
    pass


def _assert_no_secret_leak(rendered: str) -> None:
    for secret in SECRETS:
        assert secret not in rendered


# ── classification ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (DriverError(sqlstate="28P01"), AUTHENTICATION_FAILED),
        (DriverError(sqlstate="28000"), AUTHENTICATION_FAILED),
        (DriverError(sqlstate="42501"), PERMISSION_DENIED),
        (InsufficientPrivilege(sqlstate="42501"), PERMISSION_DENIED),
        (DriverError(sqlstate="42P01"), SCHEMA_MISSING),
        (DriverError(sqlstate="42703"), SCHEMA_MISSING),
        (DriverError(sqlstate="3D000"), SCHEMA_MISSING),
        (DriverError(sqlstate="08006"), CONNECTION_FAILED),
        (DriverError(pgcode="08001"), CONNECTION_FAILED),
        (DriverError(sqlstate="57014"), TIMEOUT),
        (DriverError(sqlstate="XX000"), UNEXPECTED),
        (OperationalError(), CONNECTION_FAILED),
        (TimeoutError(SECRET_DSN), TIMEOUT),
        (asyncio.TimeoutError(SECRET_DSN), TIMEOUT),
        (WorkspaceDatabaseBoundaryError(SECRET_DSN), ROLE_BOUNDARY_FAILED),
        (WorkspaceBindingNotSingle(SECRET_DSN), WORKSPACE_BINDING_FAILED),
        (WorkspaceTableNotFenced(SECRET_DSN), POLICY_MISSING),
        (RuntimeError(SECRET_DSN), UNEXPECTED),
    ],
)
def test_classification_maps_representative_exceptions_and_never_exposes_text(
    exc, expected
):
    failure = classify_probe_failure(exc)

    assert failure.reason_code == expected
    assert failure.reason_code in REASON_CODES
    assert failure.exception_type == type(exc).__name__
    _assert_no_secret_leak(json.dumps(failure.public_dict()))


def test_classification_exposes_validated_sqlstate_class_and_code():
    failure = classify_probe_failure(DriverError(sqlstate="28P01"))

    assert failure.public_dict() == {
        "reason_code": AUTHENTICATION_FAILED,
        "error_class": "DriverError",
        "sqlstate_class": "28",
        "sqlstate_code": "28P01",
    }


def test_classification_ignores_non_sqlstate_values():
    failure = classify_probe_failure(DriverError(sqlstate="s3cr3t-pw"))

    assert failure.reason_code == UNEXPECTED
    assert failure.sqlstate_code is None
    assert failure.sqlstate_class is None
    _assert_no_secret_leak(json.dumps(failure.public_dict()))


def test_classification_reads_sqlstate_from_the_cause_chain():
    wrapped = RuntimeError("probe failed")
    wrapped.__cause__ = DriverError(sqlstate="28P01")

    failure = classify_probe_failure(wrapped)

    assert failure.reason_code == AUTHENTICATION_FAILED
    assert failure.sqlstate_code == "28P01"


def test_classification_stops_on_a_cyclic_cause_chain():
    first = RuntimeError("first")
    second = RuntimeError("second")
    first.__cause__ = second
    second.__cause__ = first

    assert classify_probe_failure(first).reason_code == UNEXPECTED


def test_semantic_probe_failures_remain_runtime_errors_with_stable_messages():
    with pytest.raises(RuntimeError, match="verification_table_not_workspace_fenced"):
        raise WorkspaceTableNotFenced("verification_table_not_workspace_fenced")
    with pytest.raises(
        RuntimeError, match="verification_login_not_bound_to_exactly_one_workspace"
    ):
        raise WorkspaceBindingNotSingle(
            "verification_login_not_bound_to_exactly_one_workspace"
        )


# ── in-process readiness probe ───────────────────────────────────────────────


def _run(coro):
    return asyncio.run(coro)


def test_probe_reports_reason_code_and_keeps_checks_shape():
    def database():
        raise DriverError(sqlstate="28P01")

    probe = InProcessVerificationReadinessProbe(
        {"database": database, "registry": lambda: None}
    )
    result = _run(probe.check())

    assert result["status"] == "not_ready"
    assert result["checks"] == {"database": "unavailable", "registry": "ok"}
    assert result["check_reasons"] == {
        "database": {
            "reason_code": AUTHENTICATION_FAILED,
            "error_class": "DriverError",
            "sqlstate_class": "28",
            "sqlstate_code": "28P01",
        }
    }
    _assert_no_secret_leak(json.dumps(result))


def test_probe_omits_check_reasons_when_every_check_passes():
    probe = InProcessVerificationReadinessProbe({"database": lambda: None})

    assert _run(probe.check()) == {
        "status": "ready",
        "checks": {"database": "ok"},
    }


def test_probe_stays_not_ready_with_no_allowlisted_checks():
    probe = InProcessVerificationReadinessProbe({"secret": lambda: None})

    assert _run(probe.check()) == {"status": "not_ready", "checks": {}}


def test_probe_logs_a_stable_category_without_exception_text(caplog):
    def database():
        raise DriverError(sqlstate="28P01")

    probe = InProcessVerificationReadinessProbe({"database": database})

    with caplog.at_level(logging.WARNING, logger=diagnostics.__name__):
        _run(probe.check())

    records = [r for r in caplog.records if "verification_readiness_check_unavailable" in r.getMessage()]
    assert len(records) == 1
    record = records[0]
    assert record.exc_info is None
    assert "probe=database" in record.getMessage()
    assert f"reason_code={AUTHENTICATION_FAILED}" in record.getMessage()
    assert "sqlstate_code=28P01" in record.getMessage()
    assert record.event == "verification_readiness_check_unavailable"
    assert record.check == "database"
    assert record.reason_code == AUTHENTICATION_FAILED
    assert record.sqlstate_code == "28P01"
    assert record.error_class == "DriverError"
    _assert_no_secret_leak(caplog.text)
    _assert_no_secret_leak(
        json.dumps({k: str(v) for k, v in record.__dict__.items()}, default=str)
    )


def test_probe_logs_unexpected_failures_without_exception_text(caplog):
    def database():
        raise RuntimeError(SECRET_DSN)

    probe = InProcessVerificationReadinessProbe({"database": database})

    with caplog.at_level(logging.WARNING, logger=diagnostics.__name__):
        result = _run(probe.check())

    assert result["check_reasons"]["database"] == {
        "reason_code": UNEXPECTED,
        "error_class": "RuntimeError",
    }
    _assert_no_secret_leak(caplog.text)
    _assert_no_secret_leak(json.dumps(result))


def test_probe_supports_async_probes_and_classifies_their_failures():
    async def database():
        raise asyncio.TimeoutError(SECRET_DSN)

    probe = InProcessVerificationReadinessProbe({"database": database})
    result = _run(probe.check())

    assert result["check_reasons"]["database"] == {
        "reason_code": TIMEOUT,
        "error_class": "TimeoutError",
    }
    _assert_no_secret_leak(json.dumps(result))


def test_probe_cache_returns_isolated_copies():
    calls = []

    def database():
        calls.append(1)
        raise DriverError(sqlstate="42501")

    probe = InProcessVerificationReadinessProbe({"database": database}, cache_seconds=30)

    async def run():
        first = await probe.check()
        first["check_reasons"]["database"]["reason_code"] = "tampered"
        first["checks"]["database"] = "tampered"
        second = await probe.check()
        return second

    second = _run(run())

    assert len(calls) == 1
    assert second["checks"] == {"database": "unavailable"}
    assert second["check_reasons"]["database"]["reason_code"] == PERMISSION_DENIED


class DPoPHTTPError(RuntimeError):
    def __init__(self, status_code=400):
        self.status_code = status_code
        super().__init__(SECRET_DSN)


def test_http_status_and_error_class_are_exposed_without_exception_text():
    failure = classify_probe_failure(DPoPHTTPError(400))

    assert failure.public_dict() == {
        "reason_code": UNEXPECTED,
        "error_class": "DPoPHTTPError",
        "http_status": "400",
    }
    _assert_no_secret_leak(json.dumps(failure.public_dict()))
