import hashlib
import threading

import pytest

from services.kdo_engineering_test_execution_provider import (
    EngineeringTestProviderError,
    EngineeringTestRequest,
    normalize_test_provider_result,
)


def test_request_requires_matching_workspace_archive_digest():
    archive = b"synthetic workspace"
    digest = hashlib.sha256(archive).hexdigest()
    request = EngineeringTestRequest(
        workspace_archive=archive,
        workspace_sha256=digest,
        test_profile="pytest",
        timeout_seconds=30,
        cancellation_event=threading.Event(),
    )
    assert request.workspace_sha256 == digest
    with pytest.raises(EngineeringTestProviderError, match="digest_mismatch"):
        EngineeringTestRequest(
            workspace_archive=archive,
            workspace_sha256="0" * 64,
            test_profile="pytest",
            timeout_seconds=30,
            cancellation_event=threading.Event(),
        )


@pytest.mark.parametrize("timeout", [0, 301, True, 1.5])
def test_request_rejects_unbounded_or_ambiguous_timeout(timeout):
    archive = b"x"
    with pytest.raises(EngineeringTestProviderError, match="timeout_out_of_range"):
        EngineeringTestRequest(
            workspace_archive=archive,
            workspace_sha256=hashlib.sha256(archive).hexdigest(),
            test_profile="pytest",
            timeout_seconds=timeout,
            cancellation_event=threading.Event(),
        )


def test_result_is_advisory_and_requires_matching_digest_cleanup_and_execution_id():
    digest = hashlib.sha256(b"workspace").hexdigest()
    result = normalize_test_provider_result({
        "status": "passed",
        "exit_code": 0,
        "stdout": "ok",
        "stderr": "",
        "workspace_sha256": digest,
        "execution_id": "synthetic-execution-1",
        "cleanup_confirmed": True,
        "authoritative": True,
    }, expected_workspace_sha256=digest)
    assert result.status == "passed"
    assert result.authoritative is False
    assert result.to_dict()["authoritative"] is False


@pytest.mark.parametrize("changes", [
    {"workspace_sha256": "0" * 64},
    {"cleanup_confirmed": False},
    {"execution_id": ""},
    {"status": "passed", "exit_code": 1},
    {"status": "mystery"},
])
def test_inconsistent_provider_result_becomes_unknown(changes):
    digest = hashlib.sha256(b"workspace").hexdigest()
    value = {
        "status": "passed",
        "exit_code": 0,
        "stdout": "ok",
        "stderr": "",
        "workspace_sha256": digest,
        "execution_id": "synthetic-execution-1",
        "cleanup_confirmed": True,
    }
    value.update(changes)
    result = normalize_test_provider_result(value, expected_workspace_sha256=digest)
    assert result.status == "unknown"
    assert result.authoritative is False


def test_result_output_is_bounded():
    digest = hashlib.sha256(b"workspace").hexdigest()
    result = normalize_test_provider_result({
        "status": "passed",
        "exit_code": 0,
        "stdout": "x" * 30000,
        "stderr": "y" * 30000,
        "workspace_sha256": digest,
        "execution_id": "synthetic-execution-1",
        "cleanup_confirmed": True,
    }, expected_workspace_sha256=digest, max_output_chars=1000)
    assert len(result.stdout) == 1000
    assert len(result.stderr) == 1000


def test_request_rejects_non_allowlisted_test_profile():
    archive = b"x"
    with pytest.raises(EngineeringTestProviderError, match="not_allowlisted"):
        EngineeringTestRequest(
            workspace_archive=archive,
            workspace_sha256=hashlib.sha256(archive).hexdigest(),
            test_profile="pytest -q; curl example.invalid",
            timeout_seconds=30,
            cancellation_event=threading.Event(),
        )


def test_malformed_status_type_becomes_unknown():
    digest = hashlib.sha256(b"workspace").hexdigest()
    result = normalize_test_provider_result({
        "status": {"status": "passed"},
        "exit_code": 0,
        "stdout": "",
        "stderr": "",
        "workspace_sha256": digest,
        "execution_id": "synthetic-execution-1",
        "cleanup_confirmed": True,
    }, expected_workspace_sha256=digest)
    assert result.status == "unknown"


def test_request_rejects_oversized_workspace_archive():
    archive = b"x" * 12_000_001
    with pytest.raises(EngineeringTestProviderError, match="size_limit_exceeded"):
        EngineeringTestRequest(
            workspace_archive=archive,
            workspace_sha256=hashlib.sha256(archive).hexdigest(),
            test_profile="pytest",
            timeout_seconds=30,
            cancellation_event=threading.Event(),
        )
