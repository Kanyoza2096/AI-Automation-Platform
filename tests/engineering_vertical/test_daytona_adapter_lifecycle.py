import pytest
from types import SimpleNamespace

from services.kdo_engineering_daytona_adapter import (
    DaytonaAdapterError, DaytonaExecutionAdapter,
)


def test_sandbox_creation_failure_is_wrapped_and_does_not_leak_exception():
    def create():
        raise RuntimeError("provider detail with possible secret")
    adapter = DaytonaExecutionAdapter(api_key="fake", client_factory=lambda: SimpleNamespace(create=create))
    with pytest.raises(DaytonaAdapterError, match="daytona_sandbox_creation_failed"):
        adapter.create_execution()


def test_result_output_is_bounded():
    sandbox = SimpleNamespace(process=SimpleNamespace(
        code_run=lambda code: SimpleNamespace(exit_code=0, result="x" * 30000)
    ))
    adapter = DaytonaExecutionAdapter(api_key="fake", client_factory=lambda: SimpleNamespace(create=lambda: sandbox))
    result = adapter.submit_task(adapter.create_execution(), "synthetic")
    assert len(result.result) == 20000


def test_destroy_uses_available_sdk_method():
    calls = []
    sandbox = SimpleNamespace(delete=lambda: calls.append("delete"))
    adapter = DaytonaExecutionAdapter(api_key="fake", client_factory=lambda: None)
    adapter.destroy_execution(sandbox)
    assert calls == ["delete"]


def test_destroy_fails_closed_when_no_cleanup_method():
    adapter = DaytonaExecutionAdapter(api_key="fake", client_factory=lambda: None)
    with pytest.raises(DaytonaAdapterError, match="daytona_sandbox_cleanup_api_not_verified"):
        adapter.destroy_execution(SimpleNamespace())


def test_destroy_failure_is_reported():
    sandbox = SimpleNamespace(delete=lambda: (_ for _ in ()).throw(RuntimeError("failed")))
    adapter = DaytonaExecutionAdapter(api_key="fake", client_factory=lambda: None)
    with pytest.raises(DaytonaAdapterError, match="daytona_sandbox_cleanup_failed"):
        adapter.destroy_execution(sandbox)


def test_cancel_remains_explicitly_unverified():
    adapter = DaytonaExecutionAdapter(api_key="fake", client_factory=lambda: None)
    with pytest.raises(DaytonaAdapterError, match="daytona_cancellation_api_not_verified"):
        adapter.cancel_execution(SimpleNamespace())
