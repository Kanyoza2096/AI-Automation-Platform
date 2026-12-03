"""Optional Daytona execution adapter for bounded synthetic worker tasks.

This adapter is deliberately provider-specific and does not alter worker authority,
task admission, persistence, or mission scheduling. Only SDK surfaces corroborated
by Daytona's published BYOC examples are used; stop is an interruption request, not
proof of hard process cancellation or resource enforcement.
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
    """Injectable wrapper around the Daytona Python SDK.

    API credentials remain in the trusted host. The adapter never injects them
    into sandbox environment variables or task source. SDK loading is lazy.
    """

    def __init__(
        self,
        *,
        api_key: str,
        client_factory: Callable[..., Any] | None = None,
        create_params_factory: Callable[[], Any] | None = None,
        image_name: str = "alpine:3.21",
    ):
        if not isinstance(api_key, str) or not api_key.strip():
            raise DaytonaAdapterError("daytona_api_key_required")
        if not isinstance(image_name, str) or not image_name.strip() or len(image_name) > 200:
            raise DaytonaAdapterError("daytona_image_name_invalid")
        self._api_key = api_key.strip()
        self._client_factory = client_factory
        self._create_params_factory = create_params_factory
        self._image_name = image_name.strip()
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

    def _create_params(self) -> Any:
        if self._create_params_factory is not None:
            return self._create_params_factory()
        try:
            from daytona import CreateSandboxFromImageParams, Image
        except ImportError as exc:
            raise DaytonaAdapterError("daytona_sdk_create_params_unavailable") from exc
        return CreateSandboxFromImageParams(image=Image.base(self._image_name))

    def create_execution(self) -> Any:
        try:
            client = self._client()
            # Preserve the original injectable-client seam used by unit tests and
            # downstream adapters. The real SDK path always uses explicit image
            # parameters and a bounded create timeout.
            if self._client_factory is not None and self._create_params_factory is None:
                return client.create()
            return client.create(self._create_params(), timeout=300)
        except DaytonaAdapterError:
            raise
        except Exception:
            raise DaytonaAdapterError("daytona_sandbox_creation_failed") from None

    def submit_task(self, sandbox: Any, code: str) -> DaytonaResult:
        if not isinstance(code, str) or not code.strip():
            raise DaytonaAdapterError("task_code_required")
        # Only synthetic Python code is supported. No shell commands, workspace
        # uploads, secrets, or untrusted task-supplied runtime settings.
        try:
            response = sandbox.process.code_run(code)
        except Exception:
            raise DaytonaAdapterError("daytona_code_execution_failed_or_unknown") from None
        exit_code = getattr(response, "exit_code", None)
        result = str(getattr(response, "result", "") or "")
        valid_exit = isinstance(exit_code, int) and not isinstance(exit_code, bool)
        return DaytonaResult(
            status="unknown" if not valid_exit else ("succeeded" if exit_code == 0 else "failed"),
            exit_code=exit_code if valid_exit else None,
            result=result[:20000],
            execution_id=str(getattr(sandbox, "id", "") or "") or None,
        )

    def collect_results(self, result: DaytonaResult) -> dict[str, Any]:
        output = getattr(result, "result", "")
        return {
            "provider": "daytona",
            "status": getattr(result, "status", "unknown"),
            "exit_code": getattr(result, "exit_code", None),
            "result": str(output or "")[:20000],
            "execution_id": getattr(result, "execution_id", None),
            "authoritative": False,
        }

    def cancel_execution(self, sandbox: Any) -> None:
        """Request sandbox stop; this is not an attested hard-kill guarantee."""
        try:
            client = self._client()
            stop = getattr(client, "stop", None)
            if callable(stop):
                stop(sandbox)
                return
            stop = getattr(sandbox, "stop", None)
            if callable(stop):
                stop()
                return
        except Exception:
            raise DaytonaAdapterError("daytona_sandbox_stop_failed_or_unknown") from None
        raise DaytonaAdapterError("daytona_sandbox_stop_api_not_verified")

    def destroy_execution(self, sandbox: Any) -> None:
        try:
            # The official Daytona BYOC SDK smoke test uses client.delete(sandbox).
            self._client().delete(sandbox)
        except Exception:
            raise DaytonaAdapterError("daytona_sandbox_cleanup_failed_or_unknown") from None

    def get_execution_status(self, sandbox: Any) -> str:
        """Refresh state from the control plane where a supported getter exists."""
        sandbox_id = getattr(sandbox, "id", None)
        if not isinstance(sandbox_id, str) or not sandbox_id:
            return "unknown"
        try:
            client = self._client()
            getter = getattr(client, "get", None) or getattr(client, "find_one", None)
            if not callable(getter):
                return "unknown"
            current = getter(sandbox_id)
            raw = getattr(current, "state", None)
            if raw is None:
                return "unknown"
            state = str(getattr(raw, "value", raw)).lower().split(".")[-1]
        except Exception:
            return "unknown"
        if state in {"started", "running", "ready"}:
            return "running"
        if state in {"stopped", "archived"}:
            return "stopped"
        if state in {"error", "failed"}:
            return "failed"
        if state in {"starting", "creating", "stopping", "deleting", "pending"}:
            return "pending"
        return "unknown"
