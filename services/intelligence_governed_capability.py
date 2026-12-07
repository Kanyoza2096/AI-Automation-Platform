"""Production factory for the governed intelligence -> Action Kernel handoff.

The factory builds a real Director ``Capability`` whose handler only enqueues
an admitted intelligence ActionIntent through the canonical DecisionGate and
Action Kernel. It never executes the provider side effect inline; a durable
outbox worker drains the intent. This keeps the handoff out of test-only
composition while preserving the existing execution authority.
"""
from __future__ import annotations

from typing import Any, Mapping
import inspect

from core.request_context import RequestContext
from services.action_kernel import ActionKernel
from services.director.models import (
    Authority,
    Capability,
    ExecutionGovernanceMode,
    Risk,
    Sector,
)
from services.intelligence_action_kernel_handoff import IntelligenceActionKernelHandoff


class IntelligenceCapabilityDenied(PermissionError):
    pass


def build_intelligence_action_capability(
    *,
    kernel: ActionKernel,
    graph: Any,
    admission: Any,
    action_intent_node_id: str,
    policy: Any,
    evaluation: Any,
    request_context: RequestContext,
    mission_id: str,
    task_id: str,
    workspace_id: str,
    sector: Sector = Sector.HEALTH,
    risk: Risk = Risk.LOW,
    outbox_reader: Any = None,
    process_outbox: Any = None,
) -> Capability:
    if not mission_id or not task_id or not workspace_id:
        raise ValueError("mission_id, task_id and workspace_id are required")
    if request_context.workspace_id != workspace_id:
        raise IntelligenceCapabilityDenied("request workspace does not match capability workspace")

    async def handler(params: Mapping[str, Any]) -> dict[str, Any]:
        params = dict(params or {})
        for key, expected in (
            ("mission_id", mission_id),
            ("task_id", task_id),
            ("workspace_id", workspace_id),
        ):
            supplied = str(params.get(key) or "").strip()
            if supplied and supplied != expected:
                raise IntelligenceCapabilityDenied(f"{key} mismatch")
        handoff = IntelligenceActionKernelHandoff(kernel=kernel)
        handed = await handoff.handoff(
            graph=graph,
            admission=admission,
            action_intent_node_id=action_intent_node_id,
            policy=policy,
            evaluation=evaluation,
            request_context=request_context,
        )
        payload = {
            "status": "accepted",
            "ok": True,
            "intent_id": handed.kernel_intent_id,
            "decision_id": handed.decision_id,
            "action_type": handed.action_type,
            "workspace_id": handed.workspace_id,
            "mission_id": mission_id,
            "task_id": task_id,
            "idempotency_key": handed.idempotency_key,
            "intelligence_handoff": handed.to_dict(),
            "execution_deferred_to_outbox": True,
        }
        if outbox_reader is not None and process_outbox is not None:
            row = outbox_reader(handed.kernel_intent_id)
            if not row:
                raise IntelligenceCapabilityDenied("outbox row not found after handoff")
            row["lease_token"] = str(params.get("lease_token") or f"lease-{task_id}")
            kernel_result = process_outbox(row)
            if inspect.isawaitable(kernel_result):
                kernel_result = await kernel_result
            return {
                **dict(kernel_result or {}),
                "mission_id": mission_id,
                "task_id": task_id,
                "workspace_id": workspace_id,
                "decision_id": handed.decision_id,
                "intelligence_handoff": handed.to_dict(),
            }
        return payload

    return Capability(
        name=str(graph.snapshot()["nodes"][0].get("payload", {}).get("action_type") or ""),
        sector=sector,
        description="Governed intelligence ActionIntent handoff",
        handler=handler,
        authority=Authority.AUTO,
        risk=risk,
        governance_mode=ExecutionGovernanceMode.ACTION_KERNEL,
        action_kernel_handler=handler,
    )


__all__ = ["IntelligenceCapabilityDenied", "build_intelligence_action_capability"]
