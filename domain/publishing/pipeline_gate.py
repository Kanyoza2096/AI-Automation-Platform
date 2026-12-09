"""
Publish authorization gate — single entry before durable jobs.
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from core.pipeline import PipelineResult, run_action_pipeline
from core.request_context import RequestContext, get_request_context


def ensure_context(workspace_id: str) -> RequestContext:
    """Return the server-bound request context, never a synthetic operator."""
    ctx = get_request_context()
    if ctx is None:
        raise PermissionError("trusted_request_context_required")
    ctx.assert_workspace(str(workspace_id))
    return ctx


def gate_publish(
    *,
    workspace_id: str,
    payload: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, PipelineResult]:
    """
    Returns (allowed, result).
    When allowed, result.decision_id is a DecisionGate id for workers.
    """
    ctx = ensure_context(workspace_id)
    result = run_action_pipeline(
        action="publish",
        payload=dict(payload or {}),
        permission="write",
        ctx=ctx,
        enqueue=False,
    )
    if result.allowed and not (result.metadata or {}).get("decision_gate_id"):
        raise PermissionError("decision_gate_decision_required")
    return result.allowed, result
