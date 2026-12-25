"""Director MCP tenant binding: KDO's workspace-as-tenant identity convention.

KDO's identity model is single-level: a workspace is the tenant root, so the
tenant identifier of a workspace is that workspace identifier. The bridge binds
``tenant_id`` to the KCPG-signed workspace and treats the operator allowlist as
an authorization gate only.

These tests prove the binding is exact and fail closed: the configuration can
never assert a foreign tenant, no fallback to ``workspace_id`` from an unrelated
default (or from an engineering worker scope) exists, a caller cannot supply a
tenant, reserved Director scopes are refused, and the gateway/backend can only
agree on one identifier.
"""
from __future__ import annotations

import ast
import hashlib
import hmac
import json
import pathlib
import time
import uuid

from services.director import mcp_readonly
from services.director.mcp_readonly import (
    ENABLED_ENV,
    KCPG_SIGNING_SECRET_ENV,
    RATE_LIMIT_ENV,
    RESERVED_NON_WORKSPACE_SCOPES,
    TENANT_BINDING_CONVENTION,
    TIMEOUT_ENV,
    TOKEN_ENV,
    WORKSPACES_ENV,
    DirectorMcpAdapter,
    DirectorReadGateway,
    _load_workspace_tenants,
    build_director_mcp_adapter,
)

SECRET = "test-only-kcpg-signing-secret-at-least-32-bytes"
TOKEN = "test-only-director-mcp-bridge-token"
WORKSPACE = "ws-e6eb6528d5b9"


# --------------------------------------------------------------------------
# Minimal fakes over the real read contract
# --------------------------------------------------------------------------
class FakeStore:
    def __init__(self, missions=None):
        self._missions = missions or {}
        self.calls: list[tuple] = []

    async def list_workspace_missions(self, *, workspace_id, limit, offset):
        self.calls.append(("list_workspace_missions", workspace_id, limit, offset))
        rows = list(self._missions.get(workspace_id, []))
        return {
            "missions": rows[offset : offset + limit],
            "limit": limit,
            "offset": offset,
            "has_more": False,
            "next_offset": None,
        }


class FakeRuntime:
    def __init__(self, store):
        self.store = store


def _adapter(workspace_tenants, store=None):
    return DirectorMcpAdapter(
        gateway=DirectorReadGateway(
            get_runtime=lambda: FakeRuntime(store or FakeStore()), director=None
        ),
        token=TOKEN,
        signing_secret=SECRET,
        workspace_tenants=workspace_tenants,
    )


def signed_headers(*, workspace=WORKSPACE, request_id=None, extra=None):
    request_id = request_id or uuid.uuid4().hex
    timestamp = str(int(time.time() * 1000))
    actor = "human-subject-1"
    role = "viewer"
    canonical = "|".join((timestamp, request_id, workspace, actor, role))
    signature = hmac.new(SECRET.encode(), canonical.encode(), hashlib.sha256).hexdigest()
    headers = {
        "Authorization": f"Bearer {TOKEN}",
        "X-KCPG-Context-Timestamp": timestamp,
        "X-KCPG-Context-Request-Id": request_id,
        "X-KCPG-Context-Workspace-Id": workspace,
        "X-KCPG-Context-Actor-Id": actor,
        "X-KCPG-Context-Actor-Role": role,
        "X-KCPG-Context-Signature": signature,
    }
    headers.update(extra or {})
    return headers


async def initialize(adapter, *, workspace=WORKSPACE, extra=None):
    return await adapter.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        signed_headers(workspace=workspace, extra=extra),
    )


async def list_missions(adapter, *, workspace=WORKSPACE, extra=None):
    return await adapter.handle(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "director_list_missions", "arguments": {"limit": 10}},
        },
        signed_headers(workspace=workspace, extra=extra),
    )


# --------------------------------------------------------------------------
# The convention is declared and derived, never copied from configuration
# --------------------------------------------------------------------------
def test_binding_is_declared_on_the_adapter():
    adapter = _adapter({WORKSPACE: WORKSPACE})
    assert TENANT_BINDING_CONVENTION == "workspace_identity"
    assert adapter.tenant_binding_convention == "workspace_identity"
    assert adapter.tenant_binding_source == "signed_kcpg_workspace"
    assert adapter.workspace_tenants == {WORKSPACE: WORKSPACE}
    assert adapter.rejected_workspace_bindings == {}


def test_binding_value_is_derived_from_the_workspace_not_the_configured_value():
    # A padded/duplicated configured value still yields the workspace itself.
    adapter = _adapter({f" {WORKSPACE} ": f" {WORKSPACE} "})
    assert adapter.workspace_tenants == {WORKSPACE: WORKSPACE}


def test_non_identity_binding_is_rejected_not_coerced():
    adapter = _adapter({WORKSPACE: "tenant-legacy"})
    assert adapter.workspace_tenants == {}
    assert adapter.rejected_workspace_bindings == {
        WORKSPACE: "workspace_tenant_identity_mismatch"
    }


def test_rejected_binding_is_logged_without_the_configured_value(caplog):
    with caplog.at_level("WARNING", logger="kdo.director.mcp_readonly"):
        _adapter({WORKSPACE: "tenant-legacy"})
    messages = [record.getMessage() for record in caplog.records]
    assert any("director_mcp_tenant_binding_rejected" in message for message in messages)
    assert any("workspace_tenant_identity_mismatch" in message for message in messages)
    assert not any("tenant-legacy" in message for message in messages)


def test_empty_configured_tenant_is_rejected():
    adapter = _adapter({WORKSPACE: "   "})
    assert adapter.workspace_tenants == {}
    assert adapter.rejected_workspace_bindings == {WORKSPACE: "tenant_id_required"}


async def test_rejected_binding_cannot_be_used():
    adapter = _adapter({WORKSPACE: "tenant-legacy"})
    result = await initialize(adapter)
    assert result["error"]["code"] == -32002
    assert result["error"]["message"] == "workspace_not_authorized_for_mcp"


async def test_partially_valid_configuration_only_serves_identity_bound_workspaces():
    adapter = _adapter({WORKSPACE: WORKSPACE, "ws-b": "tenant-b"})
    assert adapter.workspace_tenants == {WORKSPACE: WORKSPACE}
    assert adapter.rejected_workspace_bindings == {"ws-b": "workspace_tenant_identity_mismatch"}

    assert "result" in await initialize(adapter, workspace=WORKSPACE)
    rejected = await initialize(adapter, workspace="ws-b")
    assert rejected["error"]["message"] == "workspace_not_authorized_for_mcp"


# --------------------------------------------------------------------------
# No fallback, no caller-supplied tenant, no cross-workspace substitution
# --------------------------------------------------------------------------
async def test_empty_allowlist_does_not_fall_back_to_any_default(monkeypatch):
    monkeypatch.setenv("DEFAULT_WORKSPACE_ID", WORKSPACE)
    monkeypatch.setenv("KDO_ENGINEERING_WORKSPACE_ID", WORKSPACE)
    monkeypatch.setenv("KDO_ENGINEERING_TENANT_ID", WORKSPACE)
    adapter = _adapter({})
    result = await initialize(adapter)
    assert result["error"]["message"] == "workspace_not_authorized_for_mcp"


def _read_env_names(source: str) -> set[str]:
    tree = ast.parse(source)
    constants = {
        target.id: node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        func = node.func
        reads_env = (
            isinstance(func, ast.Attribute)
            and func.attr == "getenv"
            and isinstance(func.value, ast.Name)
            and func.value.id == "os"
        ) or (
            isinstance(func, ast.Attribute)
            and func.attr == "get"
            and isinstance(func.value, ast.Attribute)
            and func.value.attr == "environ"
        )
        if not reads_env:
            continue
        first = node.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            names.add(first.value)
        elif isinstance(first, ast.Name) and first.id in constants:
            names.add(constants[first.id])
    return names


def test_only_declared_environment_is_read():
    source = pathlib.Path(mcp_readonly.__file__).read_text(encoding="utf-8")
    assert _read_env_names(source) == {
        ENABLED_ENV,
        TOKEN_ENV,
        WORKSPACES_ENV,
        RATE_LIMIT_ENV,
        TIMEOUT_ENV,
        KCPG_SIGNING_SECRET_ENV,
    }


def test_no_foreign_tenant_scope_name_is_referenced():
    source = pathlib.Path(mcp_readonly.__file__).read_text(encoding="utf-8")
    literals = {
        node.value.strip()
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }
    assert "KDO_ENGINEERING_TENANT_ID" not in literals
    assert "KDO_ENGINEERING_WORKSPACE_ID" not in literals
    assert "DEFAULT_WORKSPACE_ID" not in literals


async def test_caller_cannot_supply_a_tenant_header():
    store = FakeStore(missions={WORKSPACE: [{"mission_id": "m1"}]})
    adapter = _adapter({WORKSPACE: WORKSPACE, "ws-b": "ws-b"}, store=store)
    result = await list_missions(
        adapter,
        extra={
            "X-KCPG-Context-Tenant-Id": "ws-b",
            "X-Tenant-Id": "ws-b",
            "X-Workspace-Id": "ws-b",
        },
    )
    structured = result["result"]["structuredContent"]
    assert structured["workspace_id"] == WORKSPACE
    assert structured["tenant_id"] == WORKSPACE
    assert store.calls[0][1] == WORKSPACE


async def test_workspaces_bind_to_their_own_tenant_without_bleed():
    store = FakeStore(
        missions={WORKSPACE: [{"mission_id": "m-a"}], "ws-b": [{"mission_id": "m-b"}]}
    )
    adapter = _adapter({WORKSPACE: WORKSPACE, "ws-b": "ws-b"}, store=store)

    first = await list_missions(adapter, workspace=WORKSPACE)
    second = await list_missions(adapter, workspace="ws-b")

    first_scope = first["result"]["structuredContent"]
    second_scope = second["result"]["structuredContent"]
    assert (first_scope["workspace_id"], first_scope["tenant_id"]) == (WORKSPACE, WORKSPACE)
    assert (second_scope["workspace_id"], second_scope["tenant_id"]) == ("ws-b", "ws-b")
    assert [row["mission_id"] for row in first_scope["data"]["missions"]] == ["m-a"]
    assert [row["mission_id"] for row in second_scope["data"]["missions"]] == ["m-b"]
    assert [call[1] for call in store.calls] == [WORKSPACE, "ws-b"]


async def test_signed_workspace_cannot_be_swapped_for_another_workspace():
    # The envelope is signed over the workspace, so a caller that edits the
    # workspace header to another allowlisted workspace invalidates the signature.
    adapter = _adapter({WORKSPACE: WORKSPACE, "ws-b": "ws-b"})
    headers = signed_headers(workspace=WORKSPACE)
    headers["X-KCPG-Context-Workspace-Id"] = "ws-b"
    result = await adapter.handle(
        {"jsonrpc": "2.0", "id": 3, "method": "initialize"}, headers
    )
    assert result["error"]["message"] == "invalid_identity_signature"


async def test_mutated_binding_map_fails_closed():
    adapter = _adapter({WORKSPACE: WORKSPACE})
    adapter.workspace_tenants[WORKSPACE] = "tenant-legacy"
    result = await initialize(adapter)
    assert result["error"]["code"] == -32002
    assert result["error"]["message"] == "workspace_tenant_identity_mismatch"


# --------------------------------------------------------------------------
# Reserved Director scopes are not tenant workspaces
# --------------------------------------------------------------------------
def test_reserved_scopes_are_declared():
    assert RESERVED_NON_WORKSPACE_SCOPES == {"platform", "unbound", "legacy_unclassified"}


def test_reserved_scopes_are_rejected_by_the_allowlist():
    adapter = _adapter(
        {"platform": "platform", "unbound": "unbound", "legacy_unclassified": "legacy_unclassified"}
    )
    assert adapter.workspace_tenants == {}
    assert set(adapter.rejected_workspace_bindings.values()) == {"reserved_non_workspace_scope"}


async def test_reserved_scope_cannot_be_served_even_if_listed_later():
    adapter = _adapter({WORKSPACE: WORKSPACE})
    # Simulate a late/incorrect addition of a Director scope.
    adapter.workspace_tenants["platform"] = "platform"
    result = await initialize(adapter, workspace="platform")
    assert result["error"]["code"] == -32002
    assert result["error"]["message"] == "workspace_scope_not_permitted"


# --------------------------------------------------------------------------
# Gateway/backend consistency: one identifier, one enforced value
# --------------------------------------------------------------------------
def test_environment_configuration_uses_the_identity_map(monkeypatch):
    monkeypatch.setenv(WORKSPACES_ENV, json.dumps({WORKSPACE: WORKSPACE}))
    parsed = _load_workspace_tenants(json.dumps({WORKSPACE: WORKSPACE}))
    adapter = build_director_mcp_adapter(get_runtime=lambda: None, director=None)
    assert parsed == {WORKSPACE: WORKSPACE}
    assert adapter.workspace_tenants == {WORKSPACE: WORKSPACE}
    assert adapter.tenant_binding_convention == TENANT_BINDING_CONVENTION


def test_environment_configuration_with_a_foreign_tenant_is_refused(monkeypatch):
    monkeypatch.setenv(WORKSPACES_ENV, json.dumps({WORKSPACE: "tenant-legacy"}))
    adapter = build_director_mcp_adapter(get_runtime=lambda: None, director=None)
    assert adapter.workspace_tenants == {}
    assert adapter.rejected_workspace_bindings == {
        WORKSPACE: "workspace_tenant_identity_mismatch"
    }


async def test_backend_reports_exactly_the_signed_workspace_as_the_tenant():
    adapter = _adapter({WORKSPACE: WORKSPACE}, store=FakeStore())
    result = await list_missions(adapter)
    structured = result["result"]["structuredContent"]
    assert structured["tenant_id"] == structured["workspace_id"] == WORKSPACE
    assert structured["tenant_binding"] == TENANT_BINDING_CONVENTION
