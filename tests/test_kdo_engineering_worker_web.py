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
    child = FakeChild()
    monkeypatch.setattr(web.subprocess, "Popen", lambda *a, **k: child)
    supervisor = web.Supervisor({
        "KDO_ENGINEERING_WORKER_ENABLED": "false",
        "KDO_ENGINEERING_WORKER_ID": "test-worker",
    })
    supervisor.start()
    assert supervisor.live() is True
    assert supervisor.ready() is False
    supervisor.stop()
    assert child.terminated is True


def test_supervisor_prevents_duplicate_start(monkeypatch):
    child = FakeChild()
    monkeypatch.setattr(web.subprocess, "Popen", lambda *a, **k: child)
    supervisor = web.Supervisor({})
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
