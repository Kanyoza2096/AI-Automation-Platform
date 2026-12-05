from types import SimpleNamespace

import pytest

from services.kdo_engineering_daytona_adapter import (
    DaytonaAdapterError, DaytonaExecutionAdapter,
)


def _adapter(client):
    return DaytonaExecutionAdapter(
        api_key="fake",
        client_factory=lambda: client,
        create_params_factory=lambda: {"image": "alpine:3.21"},
    )


def test_create_uses_explicit_image_params_and_bounded_timeout():
    calls = []
    sandbox = SimpleNamespace(id="sbx-1")
    client = SimpleNamespace(create=lambda params, timeout: calls.append((params, timeout)) or sandbox)
    adapter = _adapter(client)
    assert adapter.create_execution() is sandbox
    assert calls == [({"image": "alpine:3.21"}, 300)]


def test_create_failure_is_wrapped_without_leaking_provider_exception():
    client = SimpleNamespace(create=lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("secret")))
    with pytest.raises(DaytonaAdapterError, match="daytona_sandbox_creation_failed") as error:
        _adapter(client).create_execution()
    assert error.value.__suppress_context__ is True


def test_result_output_is_bounded_and_has_sandbox_identity():
    sandbox = SimpleNamespace(id="sbx-2", process=SimpleNamespace(
        code_run=lambda code: SimpleNamespace(exit_code=0, result="x" * 30000)
    ))
    result = _adapter(SimpleNamespace(create=lambda *_a, **_k: sandbox)).submit_task(sandbox, "print('ok')")
    assert len(result.result) == 20000
    assert result.execution_id == "sbx-2"
    assert result.status == "succeeded"


@pytest.mark.parametrize("exit_code", [None, "0", True])
def test_missing_or_invalid_exit_code_remains_unknown(exit_code):
    sandbox = SimpleNamespace(id="sbx-3", process=SimpleNamespace(
        code_run=lambda _code: SimpleNamespace(exit_code=exit_code, result="output")
    ))
    result = _adapter(SimpleNamespace()).submit_task(sandbox, "synthetic")
    assert result.status == "unknown"
    assert result.exit_code is None


def test_stop_uses_verified_client_api_and_does_not_claim_hard_kill():
    calls = []
    sandbox = SimpleNamespace(id="sbx-4")
    adapter = _adapter(SimpleNamespace(stop=lambda sb: calls.append(sb)))
    assert adapter.cancel_execution(sandbox) is None
    assert calls == [sandbox]


def test_stop_falls_back_to_sandbox_method():
    calls = []
    adapter = _adapter(SimpleNamespace())
    adapter.cancel_execution(SimpleNamespace(stop=lambda: calls.append("stop")))
    assert calls == ["stop"]


def test_stop_fails_closed_when_api_missing():
    with pytest.raises(DaytonaAdapterError, match="daytona_sandbox_stop_api_not_verified"):
        _adapter(SimpleNamespace()).cancel_execution(SimpleNamespace())


def test_stop_failure_is_unknown():
    client = SimpleNamespace(stop=lambda _sb: (_ for _ in ()).throw(RuntimeError("failure")))
    with pytest.raises(DaytonaAdapterError, match="daytona_sandbox_stop_failed_or_unknown"):
        _adapter(client).cancel_execution(SimpleNamespace())


def test_destroy_uses_verified_client_delete_api():
    calls = []
    sandbox = SimpleNamespace(id="sbx-5")
    _adapter(SimpleNamespace(delete=lambda sb: calls.append(sb))).destroy_execution(sandbox)
    assert calls == [sandbox]


def test_destroy_failure_is_unknown():
    client = SimpleNamespace(delete=lambda _sb: (_ for _ in ()).throw(RuntimeError("failure")))
    with pytest.raises(DaytonaAdapterError, match="daytona_sandbox_cleanup_failed_or_unknown"):
        _adapter(client).destroy_execution(SimpleNamespace())


@pytest.mark.parametrize(("state", "expected"), [
    ("started", "running"), ("running", "running"), ("stopped", "stopped"),
    ("archived", "stopped"), ("error", "failed"), ("starting", "pending"),
    ("deleting", "pending"), ("unknown-state", "unknown"),
])
def test_status_refreshes_control_plane_state(state, expected):
    sandbox = SimpleNamespace(id="sbx-6", state="stale")
    client = SimpleNamespace(get=lambda _sid: SimpleNamespace(state=state))
    assert _adapter(client).get_execution_status(sandbox) == expected


def test_status_returns_unknown_if_lookup_fails_or_identity_missing():
    adapter = _adapter(SimpleNamespace(get=lambda _sid: (_ for _ in ()).throw(RuntimeError("offline"))))
    assert adapter.get_execution_status(SimpleNamespace(id="sbx-7")) == "unknown"
    assert adapter.get_execution_status(SimpleNamespace()) == "unknown"


from services.kdo_engineering_execution_provider import EngineeringExecutionProvider


def test_daytona_adapter_implements_provider_neutral_contract():
    adapter = _adapter(SimpleNamespace())
    assert isinstance(adapter, EngineeringExecutionProvider)
