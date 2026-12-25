"""HTTP transport for the read-only Director MCP bridge.

Proves the feature flag, JSON-RPC framing, method restriction, and that the
exact ``POST /director/mcp`` path bypasses the outer human middleware while
every other method/path keeps it.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from middleware.request_context_middleware import (
    DIRECTOR_MCP_TRANSPORT_PATH,
    RequestContextMiddleware,
    _is_director_mcp_transport,
)
from services.director.mcp_readonly import MAX_REQUEST_BYTES
from services.director.mcp_routes import _read_bounded_body

SECRET = "test-only-kcpg-signing-secret-at-least-32-bytes"
TOKEN = "test-only-director-mcp-bridge-token"
WORKSPACE_TENANTS = {"ws-a": "tenant-a"}


class FakeStore:
    def __init__(self, missions=None):
        self._missions = missions or []
        self.calls = []

    async def list_workspace_missions(self, *, workspace_id, limit, offset):
        self.calls.append((workspace_id, limit, offset))
        return {
            "missions": list(self._missions),
            "limit": limit,
            "offset": offset,
            "has_more": False,
            "next_offset": None,
        }


class FakeRuntime:
    def __init__(self, store):
        self.store = store


def _director_app(monkeypatch, runtime, *, flag="1"):
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "1")
    monkeypatch.setenv("KDO_DIRECTOR_MCP_ENABLED", flag)
    monkeypatch.setenv("KDO_DIRECTOR_MCP_TOKEN", TOKEN)
    monkeypatch.setenv("KCPG_CONTEXT_SIGNING_SECRET", SECRET)
    monkeypatch.setenv("KDO_DIRECTOR_MCP_WORKSPACES", json.dumps(WORKSPACE_TENANTS))
    from services.director import Director, create_app

    app = create_app(Director(supabase_client=None))
    app.state.director_mission_runtime = runtime
    return app


def signed_headers(*, workspace="ws-a", actor="human-1", role="viewer", request_id=None, token=TOKEN):
    request_id = request_id or uuid.uuid4().hex
    timestamp = str(int(time.time() * 1000))
    canonical = "|".join((timestamp, request_id, workspace, actor, role))
    signature = hmac.new(SECRET.encode(), canonical.encode(), hashlib.sha256).hexdigest()
    return {
        "Authorization": f"Bearer {token}",
        "X-KCPG-Context-Timestamp": timestamp,
        "X-KCPG-Context-Request-Id": request_id,
        "X-KCPG-Context-Workspace-Id": workspace,
        "X-KCPG-Context-Actor-Id": actor,
        "X-KCPG-Context-Actor-Role": role,
        "X-KCPG-Context-Signature": signature,
    }


def _post(client, *, method="initialize", params=None, headers=None, path="/mcp"):
    body = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    return client.post(path, json=body, headers=headers if headers is not None else signed_headers())


def test_flag_off_returns_404(monkeypatch):
    runtime = FakeRuntime(FakeStore())
    client = TestClient(_director_app(monkeypatch, runtime, flag="0"))
    response = _post(client)
    assert response.status_code == 404
    assert runtime.store.calls == []


def test_flag_on_initialize_succeeds(monkeypatch):
    runtime = FakeRuntime(FakeStore())
    client = TestClient(_director_app(monkeypatch, runtime))
    response = _post(client)
    assert response.status_code == 200
    assert response.json()["result"]["serverInfo"]["name"] == "kdo-director"


def test_missing_auth_is_jsonrpc_error(monkeypatch):
    runtime = FakeRuntime(FakeStore())
    client = TestClient(_director_app(monkeypatch, runtime))
    response = _post(client, headers={"Authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 200
    assert response.json()["error"]["message"] == "signed_kcpg_identity_required"


def test_tools_call_list_missions_happy_path(monkeypatch):
    store = FakeStore(missions=[{"mission_id": "m1", "status": "running"}])
    runtime = FakeRuntime(store)
    client = TestClient(_director_app(monkeypatch, runtime))

    response = _post(
        client,
        method="tools/call",
        params={"name": "director_list_missions", "arguments": {"limit": 5}},
    )

    assert response.status_code == 200
    structured = response.json()["result"]["structuredContent"]
    assert structured["workspace_id"] == "ws-a"
    assert structured["data"]["missions"][0]["mission_id"] == "m1"
    assert store.calls == [("ws-a", 5, 0)]


def test_non_post_method_is_not_routed(monkeypatch):
    runtime = FakeRuntime(FakeStore())
    client = TestClient(_director_app(monkeypatch, runtime))
    response = client.get("/mcp", headers=signed_headers())
    assert response.status_code == 405


def test_malformed_json_returns_parse_error(monkeypatch):
    runtime = FakeRuntime(FakeStore())
    client = TestClient(_director_app(monkeypatch, runtime))
    response = client.post(
        "/mcp",
        content=b"{not-json",
        headers={**signed_headers(), "Content-Type": "application/json"},
    )
    assert response.status_code == 400
    assert response.json()["error"]["message"] == "parse_error"


def test_notification_returns_202(monkeypatch):
    runtime = FakeRuntime(FakeStore())
    client = TestClient(_director_app(monkeypatch, runtime))
    response = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers=signed_headers(),
    )
    assert response.status_code == 202


def test_middleware_skip_is_exact_post_only():
    assert DIRECTOR_MCP_TRANSPORT_PATH == "/director/mcp"

    def request(method, path):
        return SimpleNamespace(method=method, url=SimpleNamespace(path=path))

    assert _is_director_mcp_transport(request("POST", "/director/mcp")) is True
    assert _is_director_mcp_transport(request("GET", "/director/mcp")) is False
    assert _is_director_mcp_transport(request("POST", "/director/mcp/extra")) is False
    assert _is_director_mcp_transport(request("POST", "/director/missions")) is False


def test_mounted_director_mcp_bypasses_human_middleware(monkeypatch):
    runtime = FakeRuntime(FakeStore(missions=[{"mission_id": "m1", "status": "running"}]))
    director_app = _director_app(monkeypatch, runtime)

    parent = FastAPI()
    parent.add_middleware(RequestContextMiddleware)
    parent.mount("/director", director_app)

    client = TestClient(parent)
    response = client.post(
        "/director/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        headers=signed_headers(),
    )

    assert response.status_code == 200
    assert response.json()["result"]["serverInfo"]["name"] == "kdo-director"

    # The sibling human path is still protected by the middleware.
    sibling = client.get("/director/missions", headers=signed_headers())
    assert sibling.status_code == 401


# --------------------------------------------------------------------------
# Request body size: declared length and chunked (no Content-Length)
# --------------------------------------------------------------------------
class _FakeStreamRequest:
    def __init__(self, chunks, headers=None):
        self.headers = dict(headers or {})
        self._chunks = list(chunks)
        self.consumed = False

    async def stream(self):
        self.consumed = True
        for chunk in self._chunks:
            yield chunk


async def test_read_bounded_body_rejects_oversized_declared_length():
    request = _FakeStreamRequest([b"{}"], headers={"content-length": "999999"})
    body, error = await _read_bounded_body(request, 100)
    assert body is None
    assert error.status_code == 413
    # The declared length is rejected before the body is read.
    assert request.consumed is False


async def test_read_bounded_body_rejects_oversized_chunks_without_content_length():
    request = _FakeStreamRequest([b"x" * 60, b"y" * 60])
    body, error = await _read_bounded_body(request, 100)
    assert body is None
    assert error.status_code == 413


async def test_read_bounded_body_accepts_small_chunked_body():
    request = _FakeStreamRequest([b'{"a"', b":1}"], headers={})
    body, error = await _read_bounded_body(request, 100)
    assert error is None
    assert body == b'{"a":1}'


async def test_read_bounded_body_rejects_invalid_content_length():
    request = _FakeStreamRequest([b"{}"], headers={"content-length": "not-a-number"})
    body, error = await _read_bounded_body(request, 100)
    assert body is None
    assert error.status_code == 400


def test_declared_length_oversized_body_returns_413(monkeypatch):
    runtime = FakeRuntime(FakeStore())
    client = TestClient(_director_app(monkeypatch, runtime))

    response = client.post(
        "/mcp",
        content=b"x" * (MAX_REQUEST_BYTES + 1),
        headers={**signed_headers(), "Content-Type": "application/json"},
    )

    assert response.status_code == 413
    assert response.json()["error"]["message"] == "request_too_large"
    assert runtime.store.calls == []


def test_chunked_oversized_body_without_content_length_returns_413(monkeypatch):
    runtime = FakeRuntime(FakeStore())
    client = TestClient(_director_app(monkeypatch, runtime))

    def oversized_stream():
        for _ in range(4):
            yield b"x" * (MAX_REQUEST_BYTES // 2)

    response = client.post(
        "/mcp",
        content=oversized_stream(),
        headers={**signed_headers(), "Content-Type": "application/json"},
    )

    assert response.status_code == 413
    assert response.json()["error"]["message"] == "request_too_large"
    assert runtime.store.calls == []


def test_chunked_body_at_limit_is_parsed(monkeypatch):
    runtime = FakeRuntime(FakeStore())
    client = TestClient(_director_app(monkeypatch, runtime))

    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}).encode()

    def stream():
        yield body

    response = client.post(
        "/mcp",
        content=stream(),
        headers={**signed_headers(), "Content-Type": "application/json"},
    )

    assert response.status_code == 200
    assert response.json()["result"]["serverInfo"]["name"] == "kdo-director"
