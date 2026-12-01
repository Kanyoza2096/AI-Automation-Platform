from types import SimpleNamespace
import pytest

from services.kdo_engineering_daytona_adapter import (
    DaytonaAdapterError, DaytonaExecutionAdapter,
)


def test_adapter_uses_injected_client_and_executes_code_without_sdk_import():
    sandbox = SimpleNamespace(process=SimpleNamespace(
        code_run=lambda code: SimpleNamespace(exit_code=0, result="ok")
    ))
    client = SimpleNamespace(create=lambda: sandbox)
    adapter = DaytonaExecutionAdapter(api_key="not-a-real-key", client_factory=lambda: client)
    execution = adapter.create_execution()
    result = adapter.submit_task(execution, 'print("ok")')
    assert result.status == "succeeded"
    assert result.exit_code == 0
    assert result.result == "ok"


def test_adapter_rejects_empty_key_or_code():
    with pytest.raises(DaytonaAdapterError, match="daytona_api_key_required"):
        DaytonaExecutionAdapter(api_key="")
    adapter = DaytonaExecutionAdapter(api_key="fake", client_factory=lambda: object())
    with pytest.raises(DaytonaAdapterError, match="task_code_required"):
        adapter.submit_task(object(), "  ")


def test_execution_failure_is_reported_without_claiming_success():
    sandbox = SimpleNamespace(process=SimpleNamespace(
        code_run=lambda code: SimpleNamespace(exit_code=2, result="error")
    ))
    adapter = DaytonaExecutionAdapter(api_key="fake", client_factory=lambda: SimpleNamespace(create=lambda: sandbox))
    result = adapter.submit_task(adapter.create_execution(), "bad code")
    assert result.status == "failed"
    assert result.exit_code == 2


def test_result_is_advisory_not_authoritative():
    adapter = DaytonaExecutionAdapter(api_key="fake", client_factory=lambda: None)
    assert adapter.collect_results(
        type("Result", (), {"status":"succeeded","exit_code":0,"result":"output"})()
    )["authoritative"] is False
