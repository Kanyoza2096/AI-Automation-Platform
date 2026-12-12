from __future__ import annotations

import json

from scripts import engineering_workload_auth_diagnostic as diagnostic


def test_diagnostic_requires_explicit_opt_in(monkeypatch, capsys):
    monkeypatch.delenv("KDO_ENGINEERING_WORKLOAD_AUTH_DIAGNOSTIC", raising=False)
    assert diagnostic.run() == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "status": "blocked",
        "reason": "explicit_diagnostic_opt_in_required",
    }


def test_diagnostic_performs_only_scoped_workload_authorization(monkeypatch, capsys):
    values = {
        "KDO_ENGINEERING_WORKLOAD_AUTH_DIAGNOSTIC": "true",
        "KDO_DIRECTOR_WORKLOAD_PUBLIC_ORIGIN": "https://kdo.example.test",
        "KDO_ENGINEERING_WORKSPACE_ID": "workspace-a",
        "KDO_ENGINEERING_AGENT_ID": "kdo-engineering-worker-agent-a",
        "KDO_ENGINEERING_WORKER_ID": "kdo-engineering-worker-primary-01",
        "KDO_ENGINEERING_WORKLOAD_PRIVATE_KEY_B64": "test-private-key",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)

    calls = {}

    class FakeClient:
        def __init__(self, **kwargs):
            calls["init"] = kwargs

        def authorize(self, **kwargs):
            calls["authorize"] = kwargs
            return True

    monkeypatch.setattr(diagnostic, "EngineeringWorkerWorkloadClient", FakeClient)
    assert diagnostic.run() == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "passed"
    assert payload["capability"] == "engineering:execute_build"
    assert payload["queue_polled"] is False
    assert payload["job_executed"] is False
    assert calls["authorize"] == {
        "actor_id": "kdo-engineering-worker-agent-a",
        "action": "execute_build",
        "tenant_id": "workspace-a",
        "workspace_id": "workspace-a",
    }


def test_diagnostic_fails_closed_on_authentication_error(monkeypatch, capsys):
    values = {
        "KDO_ENGINEERING_WORKLOAD_AUTH_DIAGNOSTIC": "true",
        "KDO_DIRECTOR_WORKLOAD_PUBLIC_ORIGIN": "https://kdo.example.test",
        "KDO_ENGINEERING_WORKSPACE_ID": "workspace-a",
        "KDO_ENGINEERING_AGENT_ID": "kdo-engineering-worker-agent-a",
        "KDO_ENGINEERING_WORKER_ID": "kdo-engineering-worker-primary-01",
        "KDO_ENGINEERING_WORKLOAD_PRIVATE_KEY_B64": "test-private-key",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def authorize(self, **kwargs):
            raise diagnostic.EngineeringWorkloadAuthenticationError(
                "workload_endpoint_rejected:403"
            )

    monkeypatch.setattr(diagnostic, "EngineeringWorkerWorkloadClient", FakeClient)
    assert diagnostic.run() == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "failed"
    assert payload["reason"] == "workload_endpoint_rejected"
    assert payload["queue_polled"] is False
    assert payload["job_executed"] is False
    output = capsys.readouterr().out
    assert "403" not in output
