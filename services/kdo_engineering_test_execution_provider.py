"""Provider-neutral contract for isolated task-workspace test execution.

This is a future adapter seam for the existing dynamic-quality pipeline. It does
not replace the governed build executor or grant authority to apply patches,
approve work, or release changes.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Mapping, Protocol, runtime_checkable
import threading


class EngineeringTestProviderError(RuntimeError):
    """A remote test provider failed a required contract check."""


_ALLOWED_TEST_PROFILES = frozenset({"pytest", "unittest", "compileall"})


@dataclass(frozen=True)
class EngineeringTestRequest:
    """Only a bounded task-scoped archive and host-selected test profile cross the boundary."""

    workspace_archive: bytes
    workspace_sha256: str
    test_profile: str
    timeout_seconds: int
    cancellation_event: threading.Event

    def __post_init__(self) -> None:
        if not isinstance(self.workspace_archive, bytes) or not self.workspace_archive:
            raise EngineeringTestProviderError("workspace_archive_required")
        if len(self.workspace_archive) > 12_000_000:
            raise EngineeringTestProviderError("workspace_archive_size_limit_exceeded")
        digest = hashlib.sha256(self.workspace_archive).hexdigest()
        if not isinstance(self.workspace_sha256, str) or digest != self.workspace_sha256:
            raise EngineeringTestProviderError("workspace_archive_digest_mismatch")
        if not isinstance(self.test_profile, str) or self.test_profile not in _ALLOWED_TEST_PROFILES:
            raise EngineeringTestProviderError("host_selected_test_profile_not_allowlisted")
        if (isinstance(self.timeout_seconds, bool) or not isinstance(self.timeout_seconds, int)
                or not 1 <= self.timeout_seconds <= 300):
            raise EngineeringTestProviderError("test_timeout_out_of_range")
        if not isinstance(self.cancellation_event, threading.Event):
            raise EngineeringTestProviderError("cancellation_event_required")


@dataclass(frozen=True)
class EngineeringTestResult:
    """Normalized provider evidence; never an approval or release decision."""

    status: str
    exit_code: int | None
    stdout: str
    stderr: str
    workspace_sha256: str
    execution_id: str | None
    cleanup_confirmed: bool
    authoritative: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "workspace_sha256": self.workspace_sha256,
            "execution_id": self.execution_id,
            "cleanup_confirmed": self.cleanup_confirmed,
            "authoritative": False,
        }


@runtime_checkable
class EngineeringTestExecutionProvider(Protocol):
    """Run allowlisted tests against a task-scoped workspace bundle.

    Implementations own provider sandbox create/upload/execute/download/cancel/
    destroy internally. They must return only bounded evidence and must fail
    closed if hard cancellation or resource cleanup cannot be confirmed.
    """

    def run_tests(self, request: EngineeringTestRequest) -> Mapping[str, Any]:
        """Execute the host-selected profile and return untrusted provider evidence."""


def normalize_test_provider_result(
    value: Any,
    *,
    expected_workspace_sha256: str,
    max_output_chars: int = 20000,
) -> EngineeringTestResult:
    """Normalize provider output without converting unknown outcomes into success."""
    if not isinstance(value, Mapping):
        raise EngineeringTestProviderError("provider_result_mapping_required")
    status = value.get("status")
    if not isinstance(status, str) or status not in {"passed", "failed", "timed_out", "cancelled", "unknown"}:
        status = "unknown"
    exit_code = value.get("exit_code")
    if isinstance(exit_code, bool) or (exit_code is not None and not isinstance(exit_code, int)):
        exit_code = None
        status = "unknown"
    if status == "passed" and exit_code != 0:
        status = "unknown"
    if status == "failed" and (exit_code is None or exit_code == 0):
        status = "unknown"
    if status in {"timed_out", "cancelled"} and exit_code == 0:
        status = "unknown"
    digest = value.get("workspace_sha256")
    if not isinstance(digest, str) or digest != expected_workspace_sha256:
        status = "unknown"
    cleanup = value.get("cleanup_confirmed") is True
    if not cleanup:
        status = "unknown"
    stdout = value.get("stdout", "")
    stderr = value.get("stderr", "")
    if not isinstance(stdout, str) or not isinstance(stderr, str):
        status = "unknown"
        stdout = stdout if isinstance(stdout, str) else ""
        stderr = stderr if isinstance(stderr, str) else ""
    if (isinstance(max_output_chars, bool) or not isinstance(max_output_chars, int)
            or not 100 <= max_output_chars <= 100000):
        raise EngineeringTestProviderError("output_limit_out_of_range")
    execution_id = value.get("execution_id")
    if not isinstance(execution_id, str) or not execution_id.strip():
        execution_id = None
        status = "unknown"
    return EngineeringTestResult(
        status=status,
        exit_code=exit_code,
        stdout=stdout[-max_output_chars:],
        stderr=stderr[-max_output_chars:],
        workspace_sha256=digest if isinstance(digest, str) else "",
        execution_id=execution_id,
        cleanup_confirmed=cleanup,
        authoritative=False,
    )
