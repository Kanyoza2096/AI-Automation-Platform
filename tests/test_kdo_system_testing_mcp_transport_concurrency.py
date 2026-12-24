"""Concurrency and error-handling regression tests for the KDO MCP transport.

The MCP route runs the synchronous adapter/engine inline (health performs a
Postgres probe, a full evidence-chain verification and an audit append).
Calling that directly on the event loop blocks the single Gunicorn worker, so a
slow MCP call starves every unrelated route and MCP health times out at the
gateway. The route now executes ``adapter.handle`` in Starlette's worker pool.

These tests prove:

* a slow synchronous MCP handler no longer blocks an unrelated cheap request;
* the request/response contract and fail-closed JSON-RPC errors are unchanged;
* nonce replay protection still rejects a duplicate envelope under real
  concurrency (a single shared adapter);
* an unexpected adapter exception is not swallowed by the offload.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import threading
import time
import uuid

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from middleware.request_context_middleware import KDO_MCP_TRANSPORT_PATH
from routes.kdo_system_testing_routes import router
from services.kdo_system_testing_engine import KdoSystemTestingEngine
from services.kdo_system_testing_mcp_adapter import KdoSystemTestingMcpAdapter

MCP_PATH = KDO_MCP_TRANSPORT_PATH
MCP_TEST_SECRET = "test-only-mcp-identity-secret-at-least-32-bytes"
MCP_TEST_TOKEN = "test-only-dedicated-mcp-bridge-token"
GATEWAY_WORKSPACES = {"ws-1": "tenant-1"}
SLOW_HANDLER_SECONDS = 1.0


@pytest.fixture
def engine(tmp_path):
    instance = KdoSystemTestingEngine(
        db_path=str(tmp_path / "engine.db"),
        environment="staging",
        allow_mutation=True,
        sandbox_root=str(tmp_path / "sandbox"),
    )
    yield instance
    instance.close()


def configure_gateway(monkeypatch) -> None:
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_TOKEN", MCP_TEST_TOKEN)
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_SIGNING_SECRET", MCP_TEST_SECRET)
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_ACTOR_ROLES", "")
    monkeypatch.setenv(
        "KDO_SYSTEM_TESTING_MCP_GATEWAY_WORKSPACES", json.dumps(GATEWAY_WORKSPACES)
    )


def mcp_headers(*, nonce: str | None = None):
    tenant, workspace = "tenant-1", "ws-1"
    actor, role = "verified-kcpg-human-subject", "viewer"
    scopes_csv = "kdo.testing.read"
    timestamp = str(int(time.time() * 1000))
    nonce = uuid.uuid4().hex if nonce is None else nonce
    canonical = "|".join((tenant, workspace, actor, role, scopes_csv, timestamp, nonce))
    signature = hmac.new(
        MCP_TEST_SECRET.encode(), canonical.encode(), hashlib.sha256
    ).hexdigest()
    return {
        "Authorization": f"Bearer {MCP_TEST_TOKEN}",
        "X-KDO-MCP-Tenant-Id": tenant,
        "X-KDO-MCP-Workspace-Id": workspace,
        "X-KDO-MCP-Actor-Id": actor,
        "X-KDO-MCP-Role": role,
        "X-KDO-MCP-Scopes": scopes_csv,
        "X-KDO-MCP-Timestamp": timestamp,
        "X-KDO-MCP-Nonce": nonce,
        "X-KDO-MCP-Signature": signature,
    }


def build_app(engine) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    app.state.kdo_system_testing_engine = engine

    @app.get("/__cheap")
    async def _cheap() -> dict[str, bool]:
        return {"ok": True}

    return app


def _initialize_payload(request_id: int = 1) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": request_id, "method": "initialize"}


async def test_slow_mcp_handler_does_not_block_unrelated_route(engine, monkeypatch):
    configure_gateway(monkeypatch)
    app = build_app(engine)

    started = threading.Event()

    class SlowAdapter(KdoSystemTestingMcpAdapter):
        started_at: float = 0.0

        def handle(self, payload, headers=None):
            self.started_at = time.monotonic()
            started.set()
            time.sleep(SLOW_HANDLER_SECONDS)
            return super().handle(payload, headers)

    adapter = SlowAdapter(engine=engine)
    app.state.kdo_system_testing_mcp_adapter = adapter

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        mcp_task = asyncio.create_task(
            client.post(MCP_PATH, json=_initialize_payload(), headers=mcp_headers())
        )
        # Resume once the handler has entered its blocking section. Without the
        # offload this await can only resume after the block finishes, because
        # the block runs on the event-loop thread itself.
        entered = await asyncio.to_thread(started.wait, 5.0)
        assert entered, "slow MCP handler never started"

        cheap = await client.get("/__cheap")
        cheap_done_at = time.monotonic()
        mcp_response = await mcp_task

    assert cheap.status_code == 200
    assert cheap.json() == {"ok": True}
    # The cheap request must complete while the handler is still sleeping. If
    # the handler blocked the event loop, this request could not finish until
    # the whole sleep elapsed.
    elapsed_inside_handler = cheap_done_at - adapter.started_at
    assert elapsed_inside_handler < SLOW_HANDLER_SECONDS / 2, (
        f"unrelated request only completed {elapsed_inside_handler:.3f}s after "
        "the MCP handler started; it was blocked by the handler"
    )
    assert mcp_response.status_code == 200
    assert mcp_response.json()["result"]["serverInfo"]["name"] == "kdo-system-testing"


async def test_tools_call_returns_success_through_offload(engine, monkeypatch):
    configure_gateway(monkeypatch)
    app = build_app(engine)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            MCP_PATH,
            json={
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "kdo_testing_catalog", "arguments": {}},
            },
            headers=mcp_headers(),
        )

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == 7
    assert body["result"]["isError"] is False
    assert body["result"]["structuredContent"]["total"] >= 1


async def test_unknown_tool_returns_fail_closed_jsonrpc_error(engine, monkeypatch):
    configure_gateway(monkeypatch)
    app = build_app(engine)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            MCP_PATH,
            json={
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {"name": "does_not_exist", "arguments": {}},
            },
            headers=mcp_headers(),
        )

    assert response.status_code == 200
    body = response.json()
    assert "result" not in body
    assert body["error"]["code"] == -32601
    assert body["error"]["message"] == "unknown_tool"


async def test_internal_exception_is_caught_as_jsonrpc_error(engine, monkeypatch):
    configure_gateway(monkeypatch)
    app = build_app(engine)

    class ExplodingAdapter(KdoSystemTestingMcpAdapter):
        def _call_tool(self, params, principal):
            raise RuntimeError("boom")

    app.state.kdo_system_testing_mcp_adapter = ExplodingAdapter(engine=engine)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            MCP_PATH,
            json={
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {"name": "kdo_testing_catalog", "arguments": {}},
            },
            headers=mcp_headers(),
        )

    assert response.status_code == 200
    body = response.json()
    assert body["error"]["code"] == -32603
    assert body["error"]["message"] == "internal_error"


def test_unexpected_adapter_exception_is_not_swallowed(engine, monkeypatch):
    configure_gateway(monkeypatch)
    app = build_app(engine)

    class RaisingAdapter(KdoSystemTestingMcpAdapter):
        def handle(self, payload, headers=None):
            raise RuntimeError("unexpected")

    app.state.kdo_system_testing_mcp_adapter = RaisingAdapter(engine=engine)

    client = TestClient(app, raise_server_exceptions=False)
    response = client.post(MCP_PATH, json=_initialize_payload(), headers=mcp_headers())

    # The offload must not turn an unexpected failure into a silent success.
    assert response.status_code == 500


async def test_concurrent_duplicate_nonce_rejects_replay(engine, monkeypatch):
    configure_gateway(monkeypatch)
    app = build_app(engine)
    # A single shared adapter is what the route installs on first use; pin it so
    # the test exercises one nonce store rather than an accidental second one.
    app.state.kdo_system_testing_mcp_adapter = KdoSystemTestingMcpAdapter(engine=engine)

    headers = mcp_headers(nonce="fixed-replay-nonce-0001")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        async def call(request_id: int):
            return await client.post(
                MCP_PATH, json=_initialize_payload(request_id), headers=headers
            )

        first, second = await asyncio.gather(call(1), call(2))

    bodies = [first.json(), second.json()]
    successes = [body for body in bodies if "result" in body]
    failures = [body for body in bodies if "error" in body]

    assert first.status_code == 200 and second.status_code == 200
    assert len(successes) == 1
    assert len(failures) == 1
    assert failures[0]["error"]["message"] == "replayed_identity_envelope"


async def test_concurrent_distinct_nonces_both_succeed(engine, monkeypatch):
    configure_gateway(monkeypatch)
    app = build_app(engine)
    app.state.kdo_system_testing_mcp_adapter = KdoSystemTestingMcpAdapter(engine=engine)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        async def call(request_id: int):
            return await client.post(
                MCP_PATH, json=_initialize_payload(request_id), headers=mcp_headers()
            )

        first, second = await asyncio.gather(call(21), call(22))

    for response, expected_id in ((first, 21), (second, 22)):
        assert response.status_code == 200
        body = response.json()
        assert body["id"] == expected_id
        assert body["result"]["serverInfo"]["name"] == "kdo-system-testing"
