from __future__ import annotations

import json
import threading
from http.server import ThreadingHTTPServer
from urllib.request import urlopen
from urllib.error import HTTPError

import pytest

from services import kdo_engineering_worker_web as web


class FakeChild:
    def __init__(self, code=None):
        self.code = code
        self.terminated = False

    def poll(self):
        return self.code

    def terminate(self):
        self.terminated = True
        self.code = 0

    def wait(self, timeout=None):
        return self.code

    def kill(self):
        self.code = -9


def test_disabled_supervisor_starts_inert_worker_and_is_live_not_ready(monkeypatch):
    def forbidden_spawn(*args, **kwargs):
        raise AssertionError("disabled worker must not be spawned")
    monkeypatch.setattr(web.subprocess, "Popen", forbidden_spawn)
    supervisor = web.Supervisor({
        "KDO_ENGINEERING_WORKER_ENABLED": "false",
        "KDO_ENGINEERING_WORKER_ID": "test-worker",
    })
    supervisor.start()
    assert supervisor.live() is True
    assert supervisor.ready() is False
    supervisor.stop()


def test_supervisor_prevents_duplicate_start(monkeypatch):
    supervisor = web.Supervisor({"KDO_ENGINEERING_WORKER_ENABLED": "false"})
    supervisor.start()
    with pytest.raises(RuntimeError, match="already_started"):
        supervisor.start()


def test_ready_requires_enabled_live_worker_and_fresh_ready_evidence(monkeypatch):
    child = FakeChild()
    monkeypatch.setattr(web.subprocess, "Popen", lambda *a, **k: child)
    class Evidence:
        usable = True
        reported_status = "ready"
    monkeypatch.setattr(web, "read_health_evidence", lambda *a, **k: Evidence())
    supervisor = web.Supervisor({
        "KDO_ENGINEERING_WORKER_ENABLED": "true",
        "KDO_ENGINEERING_WORKER_ID": "test-worker",
    })
    supervisor.start()
    assert supervisor.ready() is True
    child.code = 1
    assert supervisor.ready() is False


def test_ready_fails_closed_when_evidence_not_usable(monkeypatch):
    child = FakeChild()
    monkeypatch.setattr(web.subprocess, "Popen", lambda *a, **k: child)
    class Evidence:
        usable = False
        reported_status = "ready"
    monkeypatch.setattr(web, "read_health_evidence", lambda *a, **k: Evidence())
    supervisor = web.Supervisor({
        "KDO_ENGINEERING_WORKER_ENABLED": "true",
        "KDO_ENGINEERING_WORKER_ID": "test-worker",
    })
    supervisor.start()
    assert supervisor.ready() is False


def test_health_http_responses_are_generic_and_private(monkeypatch):
    child = FakeChild()
    monkeypatch.setattr(web.subprocess, "Popen", lambda *a, **k: child)
    supervisor = web.Supervisor({
        "KDO_ENGINEERING_WORKER_ENABLED": "false",
        "KDO_ENGINEERING_WORKER_ID": "private-worker",
        "KDO_ENGINEERING_TENANT_ID": "private-tenant",
        "KDO_ENGINEERING_WORKSPACE_ID": "private-workspace",
    })
    supervisor.start()
    handler = type("TestHandler", (web.Handler,), {"supervisor": supervisor})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urlopen(f"http://127.0.0.1:{server.server_port}/health/live") as response:
            payload = json.loads(response.read())
            assert response.status == 200
            assert payload == {"status": "alive"}
        with pytest.raises(HTTPError) as exc:
            urlopen(f"http://127.0.0.1:{server.server_port}/health/ready")
        payload = json.loads(exc.value.read())
        assert exc.value.code == 503
        assert payload == {"status": "not_ready"}
        assert "private-tenant" not in json.dumps(payload)
        assert "private-workspace" not in json.dumps(payload)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        supervisor.stop()


def test_disabled_supervisor_runs_only_opted_in_auth_diagnostic(monkeypatch):
    calls = []

    class Completed:
        stdout = '{"status":"passed","queue_polled":false,"job_executed":false}'
        returncode = 0

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return Completed()

    monkeypatch.setattr(web.subprocess, "run", fake_run)
    def forbidden_spawn(*args, **kwargs):
        raise AssertionError("worker must remain disabled")
    monkeypatch.setattr(web.subprocess, "Popen", forbidden_spawn)

    supervisor = web.Supervisor({
        "KDO_ENGINEERING_WORKER_ENABLED": "false",
        "KDO_ENGINEERING_WORKLOAD_AUTH_DIAGNOSTIC": "true",
    })
    supervisor.start()
    assert supervisor.live() is True
    assert supervisor.child is None
    assert supervisor.diagnostic_thread is not None
    supervisor.diagnostic_thread.join(timeout=2)
    assert len(calls) == 1
    assert calls[0][0] == [
        web.sys.executable, "-m", "scripts.engineering_workload_auth_diagnostic"
    ]
    assert calls[0][1]["timeout"] == 45
    supervisor.stop()


def test_disabled_supervisor_does_not_run_diagnostic_without_opt_in(monkeypatch):
    def forbidden_run(*args, **kwargs):
        raise AssertionError("diagnostic must require explicit opt-in")
    monkeypatch.setattr(web.subprocess, "run", forbidden_run)
    supervisor = web.Supervisor({
        "KDO_ENGINEERING_WORKER_ENABLED": "false",
        "KDO_ENGINEERING_WORKLOAD_AUTH_DIAGNOSTIC": "false",
    })
    supervisor.start()
    assert supervisor.diagnostic_thread is None
    assert supervisor.child is None
    supervisor.stop()
