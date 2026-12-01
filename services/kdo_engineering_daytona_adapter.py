"""Optional Daytona execution adapter for bounded synthetic worker tasks.

This adapter is deliberately provider-specific and does not alter worker authority,
task admission, persistence, or mission scheduling. It is an opt-in integration
surface; host-side cancellation and provider limits must be validated before use.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


class DaytonaAdapterError(RuntimeError):
    pass


@dataclass(frozen=True)
class DaytonaResult:
    status: str
    exit_code: int | None
    result: str
    execution_id: str | None = None


class DaytonaExecutionAdapter:
    """Small injectable wrapper around the Daytona Python SDK.

    The API key is read only by the trusted host. It is never included in the
    task code or sandbox environment. SDK creation is lazy, so import/testing
    this module does not require Daytona to be installed.
    """

    def __init__(self, *, api_key: str, client_factory: Callable[..., Any] | None = None):
        if not isinstance(api_key, str) or not api_key.strip():
            raise DaytonaAdapterError("daytona_api_key_required")
        self._api_key = api_key.strip()
        self._client_factory = client_factory
        self._daytona: Any = None

    def _client(self) -> Any:
        if self._daytona is not None:
            return self._daytona
        factory = self._client_factory
        if factory is None:
            try:
                from daytona import Daytona, DaytonaConfig
            except ImportError as exc:
                raise DaytonaAdapterError("daytona_sdk_not_installed") from exc
            config = DaytonaConfig(api_key=self._api_key)
            factory = lambda: Daytona(config)
        self._daytona = factory()
        return self._daytona

    def create_execution(self) -> Any:
        try:
            return self._client().create()
        except Exception as exc:
            raise DaytonaAdapterError("daytona_sandbox_creation_failed") from None

    def submit_task(self, sandbox: Any, code: str) -> DaytonaResult:
        if not isinstance(code, str) or not code.strip():
            raise DaytonaAdapterError("task_code_required")
        # This minimal adapter supports synthetic code-run tasks only. It does
        # not accept shell commands, workspace uploads, secrets, or network policy.
        try:
            response = sandbox.process.code_run(code)
        except Exception as exc:
            raise DaytonaAdapterError("daytona_code_execution_failed_or_unknown") from None
        exit_code = getattr(response, "exit_code", None)
        result = str(getattr(response, "result", "") or "")
        return DaytonaResult(
            status="unknown" if not isinstance(exit_code, int) or isinstance(exit_code, bool) else ("succeeded" if exit_code == 0 else "failed"),
            exit_code=exit_code if isinstance(exit_code, int) and not isinstance(exit_code, bool) else None,
            result=result[:20000],
        )

    def collect_results(self, result: DaytonaResult) -> dict[str, Any]:
        return {
            "provider": "daytona",
            "status": result.status,
            "exit_code": result.exit_code,
            "result": result.result[:20000],
            "authoritative": False,
        }

    def cancel_execution(self, sandbox: Any) -> None:
        # Provider SDK cancellation API is intentionally not assumed here.
        raise DaytonaAdapterError("daytona_cancellation_api_not_verified")

    def destroy_execution(self, sandbox: Any) -> None:
        try:
            close = getattr(sandbox, "delete", None) or getattr(sandbox, "destroy", None)
            if not callable(close):
                raise DaytonaAdapterError("daytona_sandbox_cleanup_api_not_verified")
            close()
        except DaytonaAdapterError:
            raise
        except Exception as exc:
            raise DaytonaAdapterError("daytona_sandbox_cleanup_failed") from None

    def get_execution_status(self, sandbox: Any) -> str:
        # The SDK's status surface has not yet been validated against a live sandbox.
        return "unknown"
