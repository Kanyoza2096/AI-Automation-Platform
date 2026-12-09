"""
Safe plugin execution boundary.

Client-supplied workspace_id is never authoritative for ordinary principals.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Optional
import inspect

from core.request_context import RequestContext, get_request_context, require_request_context


class PluginWorkspaceError(PermissionError):
    pass


def resolve_plugin_workspace(
    client_workspace_id: Optional[str] = None,
    *,
    ctx: Optional[RequestContext] = None,
) -> str:
    """
    For ordinary users: body.workspace_id is ignored.
    For species operators: optional cross-workspace selection is allowed.
    """
    context = ctx or get_request_context()
    if context is None:
        # Fail closed when no request context — do not default to client value
        raise PluginWorkspaceError(
            "Plugin execution requires authenticated RequestContext"
        )
    return context.effective_workspace(client_workspace_id)


def run_plugin(
    execute_fn: Callable[..., Dict[str, Any]],
    command: str,
    params: Dict[str, Any],
    *,
    client_workspace_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Invoke a plugin execute(command, params, workspace_id=...) with enforced tenancy.
    """
    workspace_id = resolve_plugin_workspace(client_workspace_id)
    # Strip any client workspace from params so plugins cannot re-read it
    safe_params = {k: v for k, v in (params or {}).items() if k != "workspace_id"}
    return execute_fn(command, safe_params, workspace_id=workspace_id)


class PluginExecutionDenied(PermissionError):
    pass


async def run_governed_plugin(
    kernel: Any,
    *,
    ctx: Optional[RequestContext] = None,
    command: str,
    params: Optional[Dict[str, Any]] = None,
    action_type: str,
    decision_id: str,
    idempotency_key: str,
    risk_level: str = "low",
    client_workspace_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Execute a side-effecting plugin command through the Action Kernel.

    Tenant scope comes only from the authenticated RequestContext. The caller
    must hold ``plugin:execute`` (owner/admin/operator or an explicit grant),
    provide an existing DecisionGate decision, and the Action Kernel revalidates
    action/workspace binding and enforces the durable outbox.
    """
    context = ctx or get_request_context()
    if context is None:
        raise PluginExecutionDenied("Plugin execution requires authenticated RequestContext")
    workspace_id = resolve_plugin_workspace(client_workspace_id, ctx=context)
    context.assert_workspace(workspace_id)
    if not context.has_permission("plugin:execute"):
        raise PluginExecutionDenied("plugin:execute capability is required")
    if not str(action_type or "").strip():
        raise PluginExecutionDenied("action_type is required")
    if not str(decision_id or "").strip():
        raise PluginExecutionDenied("DecisionGate decision_id is required")
    if not str(idempotency_key or "").strip():
        raise PluginExecutionDenied("idempotency_key is required")
    execute = getattr(kernel, "execute", None)
    if not callable(execute):
        raise PluginExecutionDenied("Action Kernel is required")
    safe_params = {
        key: value for key, value in (params or {}).items() if key != "workspace_id"
    }
    safe_params["plugin_command"] = str(command or "").strip()
    result = execute(
        workspace_id=workspace_id,
        action_type=str(action_type).strip(),
        parameters=safe_params,
        decision_id=str(decision_id).strip(),
        idempotency_key=str(idempotency_key).strip(),
        risk_level=str(risk_level or "low").strip().lower(),
        source="plugin_execution",
    )
    if inspect.isawaitable(result):
        result = await result
    return result
