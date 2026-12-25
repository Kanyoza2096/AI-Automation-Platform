"""Read-only Director MCP bridge: identity, scoping, redaction and failures.

These tests exercise the real adapter and the real read gateway against a
fake runtime that implements the same store contract the Director routes use.
They prove: only read tools exist, identity is the verified KCPG envelope,
workspace scope comes from the operator allowlist, cross-workspace reads fail,
and upstream text/secrets are never returned.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
import uuid
from types import SimpleNamespace


from services.director.mcp_readonly import (
    MCP_TOOLS,
    REPLAY_RATE_LIMIT_SCOPE,
    TENANT_BINDING_CONVENTION,
    TOOL_BY_NAME,
    DirectorMcpAdapter,
    DirectorReadGateway,
    _detected_worker_count,
    _sanitize,
)
from services.director.orchestration.mission_health import MissionHealthAssessment
from services.director.orchestration.runtime import MissionRuntimeConflict, MissionRuntimeNotFound

SECRET = "test-only-kcpg-signing-secret-at-least-32-bytes"
TOKEN = "test-only-director-mcp-bridge-token"
WORKSPACE_TENANTS = {"ws-a": "ws-a", "ws-b": "ws-b"}


# --------------------------------------------------------------------------
# Fake runtime implementing the real store contract
# --------------------------------------------------------------------------
class FakeStore:
    def __init__(self, missions=None, tasks=None):
        self._missions = missions or {}
        self._tasks = tasks or {}
        self.calls: list[tuple] = []
        self.fail_with: Exception | None = None

    async def list_workspace_missions(self, *, workspace_id, limit, offset):
        self.calls.append(("list_workspace_missions", workspace_id, limit, offset))
        if self.fail_with is not None:
            raise self.fail_with
        rows = list(self._missions.get(workspace_id, []))
        page = rows[offset : offset + limit]
        return {
            "missions": page,
            "limit": limit,
            "offset": offset,
            "has_more": len(rows) > offset + limit,
            "next_offset": offset + limit if len(rows) > offset + limit else None,
        }

    async def get_workspace_task(self, *, task_id, workspace_id, mission_id):
        self.calls.append(("get_workspace_task", workspace_id, mission_id, task_id))
        return self._tasks.get((workspace_id, mission_id, task_id))


class FakeRuntime:
    def __init__(self, store, snapshots=None):
        self.store = store
        self._snapshots = snapshots or {}
        self.fail_with: Exception | None = None

    async def load_snapshot(self, *, mission_id, workspace_id):
        if self.fail_with is not None:
            raise self.fail_with
        snapshot = self._snapshots.get((workspace_id, mission_id))
        if snapshot is None:
            raise MissionRuntimeNotFound("mission_not_found")
        return snapshot

    async def assess_mission_health(
        self, *, mission_id, workspace_id, expected_version, stale_after_seconds
    ):
        snapshot = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        if expected_version is not None and expected_version != snapshot.version:
            raise MissionRuntimeConflict("mission_version_conflict")
        return MissionHealthAssessment(
            classification="healthy",
            mission_id=mission_id,
            scope_type="workspace",
            workspace_id=workspace_id,
            mission_version=snapshot.version,
            reason_codes=(),
            evidence_event_ids=(),
            task_counts=(("completed", 1),),
        )


def _snapshot(mission_id, *, task_ids=("t1",), version=3, status="running", state=None):
    return SimpleNamespace(
        mission_id=mission_id,
        task_ids=tuple(task_ids),
        version=version,
        status=status,
        state_snapshot=state or {},
    )


def _gateway(runtime, director=None):
    return DirectorReadGateway(get_runtime=lambda: runtime, director=director)


def _adapter(gateway, *, rate_limit=60, timeout=2.0):
    return DirectorMcpAdapter(
        gateway=gateway,
        token=TOKEN,
        signing_secret=SECRET,
        workspace_tenants=WORKSPACE_TENANTS,
        rate_limit_per_minute=rate_limit,
        timeout_seconds=timeout,
    )


def signed_headers(
    *,
    workspace="ws-a",
    actor="human-subject-1",
    role="viewer",
    request_id=None,
    timestamp=None,
    secret=SECRET,
    token=TOKEN,
    platform_role=None,
):
    request_id = request_id or uuid.uuid4().hex
    timestamp = str(int(time.time() * 1000)) if timestamp is None else str(timestamp)
    parts = (timestamp, request_id, workspace, actor, role)
    canonical = "|".join(parts + (platform_role,)) if platform_role is not None else "|".join(parts)
    signature = hmac.new(secret.encode(), canonical.encode(), hashlib.sha256).hexdigest()
    headers = {
        "Authorization": f"Bearer {token}",
        "X-KCPG-Context-Timestamp": timestamp,
        "X-KCPG-Context-Request-Id": request_id,
        "X-KCPG-Context-Workspace-Id": workspace,
        "X-KCPG-Context-Actor-Id": actor,
        "X-KCPG-Context-Actor-Role": role,
        "X-KCPG-Context-Signature": signature,
    }
    if platform_role is not None:
        headers["X-KCPG-Context-Platform-Role"] = platform_role
    return headers


async def call(adapter, method, *, params=None, headers=None):
    payload = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        payload["params"] = params
    return await adapter.handle(payload, headers or signed_headers())


def tool_call(adapter, name, arguments=None, *, headers=None):
    return call(
        adapter,
        "tools/call",
        params={"name": name, "arguments": arguments or {}},
        headers=headers,
    )


# --------------------------------------------------------------------------
# Tool surface
# --------------------------------------------------------------------------
def test_tool_surface_is_read_only_and_director_named():
    names = {tool["name"] for tool in MCP_TOOLS}
    assert names == {
        "director_list_missions",
        "director_mission_health",
        "director_task_status",
        "director_task_evidence",
        "director_list_proposals",
    }
    for tool in MCP_TOOLS:
        assert tool["annotations"]["readOnlyHint"] is True
        assert tool["annotations"]["destructiveHint"] is False
    # No System Testing tool is reused and no mutation/dispatch/publish tool exists.
    forbidden = ("kdo_testing", "dispatch", "publish", "approve", "execute", "admit", "certify", "deploy")
    for name in names:
        assert not any(word in name for word in forbidden), name


async def test_initialize_and_ping():
    adapter = _adapter(_gateway(FakeRuntime(FakeStore())))
    init = await call(adapter, "initialize")
    assert init["result"]["serverInfo"]["name"] == "kdo-director"
    assert "read-only" in init["result"]["instructions"].lower()
    ping = await call(adapter, "ping")
    assert ping["result"] == {}


async def test_tools_list_reports_read_only_tools():
    adapter = _adapter(_gateway(FakeRuntime(FakeStore())))
    result = await call(adapter, "tools/list")
    assert {t["name"] for t in result["result"]["tools"]} == set(TOOL_BY_NAME)


async def test_unknown_method_is_rejected():
    adapter = _adapter(_gateway(FakeRuntime(FakeStore())))
    result = await call(adapter, "resources/list")
    assert result["error"]["code"] == -32601


# --------------------------------------------------------------------------
# Authentication
# --------------------------------------------------------------------------
async def test_missing_token_config_fails_closed():
    adapter = DirectorMcpAdapter(
        gateway=_gateway(FakeRuntime(FakeStore())),
        token="",
        signing_secret=SECRET,
        workspace_tenants=WORKSPACE_TENANTS,
    )
    result = await call(adapter, "initialize")
    assert result["error"]["message"] == "mcp_not_configured"


async def test_missing_bearer_is_rejected():
    adapter = _adapter(_gateway(FakeRuntime(FakeStore())))
    headers = signed_headers()
    headers.pop("Authorization")
    result = await call(adapter, "initialize", headers=headers)
    assert result["error"]["message"] == "bearer_token_required"


async def test_invalid_bearer_is_rejected():
    adapter = _adapter(_gateway(FakeRuntime(FakeStore())))
    result = await call(adapter, "initialize", headers=signed_headers(token="wrong-token"))
    assert result["error"]["message"] == "invalid_bearer_token"


async def test_missing_signed_identity_is_rejected():
    adapter = _adapter(_gateway(FakeRuntime(FakeStore())))
    result = await call(adapter, "initialize", headers={"Authorization": f"Bearer {TOKEN}"})
    assert result["error"]["message"] == "signed_kcpg_identity_required"


async def test_incomplete_signed_identity_is_rejected():
    adapter = _adapter(_gateway(FakeRuntime(FakeStore())))
    headers = signed_headers()
    headers.pop("X-KCPG-Context-Signature")
    result = await call(adapter, "initialize", headers=headers)
    assert result["error"]["message"] == "incomplete_signed_kcpg_identity"


async def test_expired_identity_is_rejected():
    adapter = _adapter(_gateway(FakeRuntime(FakeStore())))
    old = int(time.time() * 1000) - 10 * 60 * 1000
    result = await call(adapter, "initialize", headers=signed_headers(timestamp=old))
    assert result["error"]["message"] == "expired_identity_envelope"


async def test_invalid_signature_is_rejected():
    adapter = _adapter(_gateway(FakeRuntime(FakeStore())))
    result = await call(adapter, "initialize", headers=signed_headers(secret="a-different-secret-of-at-least-32-bytes"))
    assert result["error"]["message"] == "invalid_identity_signature"


async def test_unmapped_workspace_is_rejected():
    adapter = _adapter(_gateway(FakeRuntime(FakeStore())))
    result = await call(adapter, "initialize", headers=signed_headers(workspace="ws-unmapped"))
    assert result["error"]["message"] == "workspace_not_authorized_for_mcp"


async def test_missing_workspace_tenant_map_fails_closed():
    adapter = DirectorMcpAdapter(
        gateway=_gateway(FakeRuntime(FakeStore())),
        token=TOKEN,
        signing_secret=SECRET,
        workspace_tenants={},
    )
    result = await call(adapter, "initialize")
    assert result["error"]["message"] == "workspace_not_authorized_for_mcp"


async def test_short_signing_secret_fails_closed():
    adapter = DirectorMcpAdapter(
        gateway=_gateway(FakeRuntime(FakeStore())),
        token=TOKEN,
        signing_secret="short",
        workspace_tenants=WORKSPACE_TENANTS,
    )
    result = await call(adapter, "initialize")
    assert result["error"]["message"] == "kcpg_signing_not_configured"


async def test_invalid_role_is_rejected():
    adapter = _adapter(_gateway(FakeRuntime(FakeStore())))
    result = await call(adapter, "initialize", headers=signed_headers(role="root"))
    assert result["error"]["message"] == "invalid_workspace_role"


async def test_workload_target_is_rejected():
    adapter = _adapter(_gateway(FakeRuntime(FakeStore())))
    headers = signed_headers()
    headers["X-KCPG-Context-Workload-Htu"] = "https://example.test/api/v1/commands/x"
    result = await call(adapter, "initialize", headers=headers)
    assert result["error"]["message"] == "workload_target_not_permitted"


async def test_replayed_request_id_is_rejected():
    adapter = _adapter(_gateway(FakeRuntime(FakeStore())))
    headers = signed_headers()
    first = await call(adapter, "initialize", headers=headers)
    assert "result" in first
    second = await call(adapter, "initialize", headers=headers)
    assert second["error"]["message"] == "replayed_identity_envelope"


async def test_rate_limit_is_enforced():
    adapter = _adapter(_gateway(FakeRuntime(FakeStore())), rate_limit=2)
    assert "result" in await call(adapter, "initialize", headers=signed_headers())
    assert "result" in await call(adapter, "initialize", headers=signed_headers())
    third = await call(adapter, "initialize", headers=signed_headers())
    assert third["error"]["message"] == "rate_limited"


# --------------------------------------------------------------------------
# Tool dispatch and workspace isolation
# --------------------------------------------------------------------------
async def test_list_missions_uses_verified_workspace_and_envelope():
    store = FakeStore(missions={"ws-a": [{"mission_id": "m1", "status": "running"}]})
    adapter = _adapter(_gateway(FakeRuntime(store)))

    result = await tool_call(adapter, "director_list_missions", {"limit": 10, "offset": 0})

    assert result["result"]["isError"] is False
    structured = result["result"]["structuredContent"]
    assert structured["source_route"] == "GET /director/missions"
    assert structured["workspace_id"] == "ws-a"
    assert structured["tenant_id"] == "ws-a"
    assert structured["tenant_binding"] == TENANT_BINDING_CONVENTION
    assert structured["read_only"] is True
    assert structured["execution_authority_granted"] is False
    assert structured["publish_authority_granted"] is False
    assert structured["data"]["missions"][0]["mission_id"] == "m1"
    assert store.calls[0] == ("list_workspace_missions", "ws-a", 10, 0)


async def test_cross_workspace_mission_is_not_found():
    # The mission exists in ws-b; a ws-a principal must not see it.
    runtime = FakeRuntime(FakeStore(), snapshots={("ws-b", "m-b"): _snapshot("m-b")})
    adapter = _adapter(_gateway(runtime))

    result = await tool_call(
        adapter, "director_mission_health", {"mission_id": "m-b"}, headers=signed_headers(workspace="ws-a")
    )

    assert result["result"]["isError"] is True
    assert result["result"]["structuredContent"]["error"]["message"] == "mission_not_found"


async def test_mission_health_happy_path():
    runtime = FakeRuntime(FakeStore(), snapshots={("ws-a", "m1"): _snapshot("m1", version=7)})
    adapter = _adapter(_gateway(runtime))

    result = await tool_call(adapter, "director_mission_health", {"mission_id": "m1"})

    data = result["result"]["structuredContent"]["data"]
    assert data["classification"] == "healthy"
    assert data["mission_version"] == 7
    assert result["result"]["structuredContent"]["source_route"] == "GET /director/missions/{mission_id}/health"


async def test_mission_health_version_conflict():
    runtime = FakeRuntime(FakeStore(), snapshots={("ws-a", "m1"): _snapshot("m1", version=7)})
    adapter = _adapter(_gateway(runtime))

    result = await tool_call(
        adapter, "director_mission_health", {"mission_id": "m1", "expected_version": 3}
    )

    assert result["result"]["structuredContent"]["error"]["message"] == "mission_version_conflict"


async def test_task_status_requires_mission_membership():
    runtime = FakeRuntime(
        FakeStore(tasks={("ws-a", "m1", "t1"): {"status": "completed", "payload": {"capability": "content.write"}}}),
        snapshots={("ws-a", "m1"): _snapshot("m1", task_ids=("t1",))},
    )
    adapter = _adapter(_gateway(runtime))

    ok = await tool_call(adapter, "director_task_status", {"mission_id": "m1", "task_id": "t1"})
    assert ok["result"]["structuredContent"]["data"]["task_status"] == "completed"
    assert ok["result"]["structuredContent"]["data"]["task_capability"] == "content.write"

    missing = await tool_call(adapter, "director_task_status", {"mission_id": "m1", "task_id": "t-other"})
    assert missing["result"]["structuredContent"]["error"]["message"] == "task_not_found"


async def test_task_evidence_redacts_secrets_and_provider_payloads():
    task_result = {
        "summary": "draft complete",
        "verification_record": {"signature": "ed25519:abc", "signer_key_id": "k1", "result": "PASS"},
        "raw_response": "provider raw text",
        "api_key": "sk-should-not-leak",
        "agent_contributions": [{"engine_id": "content_drafting", "findings": "ok"}],
    }
    runtime = FakeRuntime(
        FakeStore(tasks={("ws-a", "m1", "t1"): {"status": "completed", "payload": {"capability": "content.write"}}}),
        snapshots={
            ("ws-a", "m1"): _snapshot("m1", task_ids=("t1",), state={"task_results": {"t1": task_result}})
        },
    )
    adapter = _adapter(_gateway(runtime))

    result = await tool_call(adapter, "director_task_evidence", {"mission_id": "m1", "task_id": "t1"})
    data = result["result"]["structuredContent"]["data"]

    assert data["task_result"]["summary"] == "draft complete"
    assert "raw_response" not in data["task_result"]
    assert "api_key" not in data["task_result"]
    assert "signature" not in data["task_result"]["verification_record"]
    assert "signer_key_id" not in data["task_result"]["verification_record"]
    assert data["task_result"]["verification_record"]["result"] == "PASS"
    assert data["agent_contributions"][0]["engine_id"] == "content_drafting"


async def test_list_proposals_requires_storage():
    adapter = _adapter(_gateway(FakeRuntime(FakeStore()), director=SimpleNamespace(store=None)))
    result = await tool_call(adapter, "director_list_proposals", {})
    assert result["result"]["structuredContent"]["error"]["message"] == "scheduled_proposal_storage_unavailable"


class _FakeQuery:
    def __init__(self, rows):
        self._rows = rows
        self.filters = {}

    def select(self, *_args, **_kwargs):
        return self

    def eq(self, key, value):
        self.filters[key] = value
        return self

    def order(self, *_args, **_kwargs):
        return self

    def range(self, *_args, **_kwargs):
        return self

    def execute(self):
        rows = [row for row in self._rows if all(row.get(k) == v for k, v in self.filters.items())]
        return SimpleNamespace(data=rows)


class _FakeSupabase:
    def __init__(self, rows):
        self._rows = rows

    def table(self, _name):
        return _FakeQuery(self._rows)


async def test_list_proposals_happy_path_is_scoped_and_redacted():
    rows = [
        {
            "proposal_id": "p1",
            "workspace_id": "ws-a",
            "status": "pending",
            "payload": {"title": "Post", "api_key": "sk-leak"},
        },
        {
            "proposal_id": "p2",
            "workspace_id": "ws-b",
            "status": "pending",
            "payload": {"title": "Other"},
        },
    ]
    director = SimpleNamespace(store=SimpleNamespace(supabase=_FakeSupabase(rows)))
    adapter = _adapter(_gateway(FakeRuntime(FakeStore()), director=director))

    result = await tool_call(adapter, "director_list_proposals", {"limit": 10})

    data = result["result"]["structuredContent"]["data"]
    assert [item["proposal_id"] for item in data["proposals"]] == ["p1"]
    assert "api_key" not in data["proposals"][0]["payload"]
    assert data["admission_required"] is True
    assert data["external_action_authority_granted"] is False


async def test_platform_super_admin_does_not_widen_workspace_scope():
    store = FakeStore(missions={"ws-a": [{"mission_id": "m1"}]})
    adapter = _adapter(_gateway(FakeRuntime(store)))

    result = await tool_call(
        adapter,
        "director_list_missions",
        {},
        headers=signed_headers(workspace="ws-a", platform_role="super_admin"),
    )

    assert result["result"]["isError"] is False
    assert result["result"]["structuredContent"]["workspace_id"] == "ws-a"
    assert store.calls[0][1] == "ws-a"


async def test_unknown_tool_is_rejected():
    adapter = _adapter(_gateway(FakeRuntime(FakeStore())))
    result = await tool_call(adapter, "director_dispatch_mission", {})
    assert result["error"]["code"] == -32601
    assert result["error"]["message"] == "unknown_tool"


async def test_unknown_arguments_are_rejected():
    adapter = _adapter(_gateway(FakeRuntime(FakeStore())))
    result = await tool_call(adapter, "director_list_missions", {"workspace_id": "ws-b"})
    assert result["error"]["message"] == "unknown_arguments"


async def test_limit_out_of_range_is_rejected():
    adapter = _adapter(_gateway(FakeRuntime(FakeStore())))
    result = await tool_call(adapter, "director_list_missions", {"limit": 5000})
    assert result["error"]["message"] == "limit_out_of_range"


# --------------------------------------------------------------------------
# Upstream failures never leak
# --------------------------------------------------------------------------
class StubGateway:
    def __init__(self, *, exc=None, delay=0.0):
        self._exc = exc
        self._delay = delay

    async def list_missions(self, **_kwargs):
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._exc is not None:
            raise self._exc
        return {"missions": []}

    async def mission_health(self, **_kwargs):
        raise AssertionError("unused")

    async def task_status(self, **_kwargs):
        raise AssertionError("unused")

    async def task_evidence(self, **_kwargs):
        raise AssertionError("unused")

    async def list_proposals(self, **_kwargs):
        raise AssertionError("unused")


async def test_upstream_error_is_generic_and_does_not_leak_text():
    gateway = StubGateway(exc=RuntimeError("dsn=postgres://user:secret@host/db"))
    adapter = _adapter(gateway)
    result = await tool_call(adapter, "director_list_missions", {})
    assert result["result"]["isError"] is True
    assert result["result"]["structuredContent"]["error"]["message"] == "upstream_unavailable"
    assert "postgres" not in json.dumps(result)


async def test_upstream_timeout_is_bounded():
    adapter = _adapter(StubGateway(delay=1.0), timeout=0.05)
    result = await tool_call(adapter, "director_list_missions", {})
    assert result["result"]["structuredContent"]["error"]["message"] == "upstream_timeout"


# --------------------------------------------------------------------------
# Sanitizer
# --------------------------------------------------------------------------
def test_sanitizer_bounds_and_strips():
    payload = {
        "keep": "x" * 5000,
        "token": "secret",
        "nested": {"authorization": "Bearer x", "ok": 1},
        "items": list(range(100)),
    }
    sanitized = _sanitize(payload)
    assert "token" not in sanitized
    assert "authorization" not in sanitized["nested"]
    assert sanitized["nested"]["ok"] == 1
    assert len(sanitized["keep"]) <= 2001
    assert sanitized["items"][-1].startswith("<truncated:")


async def test_notifications_return_no_body():
    adapter = _adapter(_gateway(FakeRuntime(FakeStore())))
    payload = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    assert await adapter.handle(payload, signed_headers()) is None


# --------------------------------------------------------------------------
# Process-local replay/rate-limit state: single-instance-only enforcement
# --------------------------------------------------------------------------
def test_adapter_declares_process_local_single_instance_scope():
    adapter = _adapter(_gateway(FakeRuntime(FakeStore())))
    assert REPLAY_RATE_LIMIT_SCOPE == "process_local"
    assert adapter.replay_rate_limit_scope == "process_local"
    assert adapter.single_instance_only is True
    assert adapter.worker_count == 1


async def test_multi_worker_configuration_fails_closed():
    adapter = DirectorMcpAdapter(
        gateway=_gateway(FakeRuntime(FakeStore())),
        token=TOKEN,
        signing_secret=SECRET,
        workspace_tenants=WORKSPACE_TENANTS,
        worker_count=2,
    )
    result = await call(adapter, "initialize")
    assert result["error"]["message"] == "multi_worker_not_supported_process_local_state"


def test_detected_worker_count_reads_standard_env(monkeypatch):
    for name in ("WEB_CONCURRENCY", "GUNICORN_WORKERS", "UVICORN_WORKERS"):
        monkeypatch.delenv(name, raising=False)
    assert _detected_worker_count() == 1
    monkeypatch.setenv("WEB_CONCURRENCY", "4")
    assert _detected_worker_count() == 4
    monkeypatch.setenv("GUNICORN_WORKERS", "not-a-number")
    assert _detected_worker_count() == 4
    monkeypatch.setenv("UVICORN_WORKERS", "2")
    assert _detected_worker_count() == 4
