import pytest
from types import SimpleNamespace

from services.kdo_engineering_daytona_adapter import (
    DaytonaAdapterError, DaytonaExecutionAdapter,
)


def test_sandbox_creation_failure_is_wrapped_and_does_not_leak_exception():
    def create():
        raise RuntimeError("provider detail with possible secret")
    adapter = DaytonaExecutionAdapter(api_key="fake", client_factory=lambda: SimpleNamespace(create=create))
    with pytest.raises(DaytonaAdapterError, match="daytona_sandbox_creation_failed") as error:
        adapter.create_execution()
    assert error.value.__suppress_context__ is True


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

 
@pytest.mark.parametrize("exit_code", [None, "0", True])
def test_missing_or_invalid_exit_code_remains_unknown(exit_code):
    sandbox = SimpleNamespace(process=SimpleNamespace(
        code_run=lambda code: SimpleNamespace(exit_code=exit_code, result="output")
    ))
    adapter = DaytonaExecutionAdapter(api_key="fake", client_factory=lambda: SimpleNamespace(create=lambda: sandbox))
    result = adapter.submit_task(adapter.create_execution(), "synthetic")
    assert result.status == "unknown"
    assert result.exit_code is None


from services.kdo_engineering_execution_provider import EngineeringExecutionProvider


def test_daytona_adapter_implements_provider_neutral_contract():
    adapter = DaytonaExecutionAdapter(api_key="fake", client_factory=lambda: None)
    assert isinstance(adapter, EngineeringExecutionProvider)
    assert adapter.get_execution_status(object()) == "unknown"
