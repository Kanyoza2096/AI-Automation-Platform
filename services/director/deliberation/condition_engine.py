"""Director governance for Condition Engine actions.

The Condition Engine proposes content mutations (boost, reduce, safe mode).
Before any of them crosses the durable execution boundary the Director must
return a confirmed approval. A blocked, escalated, unavailable or unconfirmed
decision means no side effect, exactly as the retired governance fence required.

This module does not execute authority: it gates an action and then hands the
mutation to ``ExternalActionExecutor`` with its idempotency/lease/receipt
contract.
"""

from __future__ import annotations

import logging
from typing import Any, Dict

from .authority import deliberate_action
from .models import GovernanceDecision

logger = logging.getLogger("kanyoza.director.deliberation.condition_engine")

_SUPPORTED_ACTIONS = {
    "increase_similar_content",
    "reduce_underperforming_content",
    "reduce_content_risk",
}

_PROPOSAL_TYPES = {
    "increase_similar_content": "campaign_launch",
    "reduce_underperforming_content": "content_creation",
    "reduce_content_risk": "security_action",
    "run_experiment": "campaign_launch",
    "change_posting_time": "content_creation",
    "change_content_type": "content_creation",
}


def _proposal_type(action: str) -> str:
    return _PROPOSAL_TYPES.get(action, "general")


def bind_condition_engine_with_director_governance(condition_engine) -> None:
    """Bind the Condition Engine executor to Director governance."""

    async def director_governed_executor(plan) -> Dict[str, Any]:
        from services.content_engine import content_engine
        from services.execution_ledger import ExecutionLedger
        from services.external_action_executor import ExternalActionExecutor

        action = plan.action
        brand_id = plan.brand_id
        params = plan.parameters or {}

        decision = await deliberate_action(
            action_name=action,
            source_engine="condition_engine",
            description=plan.reason or f"Execute {action}",
            proposal_type=_proposal_type(action),
            metadata={
                "brand_id": brand_id,
                "workspace_id": params.get("workspace_id", ""),
                "engagement_ratio": params.get("engagement_ratio", 0.0),
                "system_health": params.get("system_health", 80),
            },
            action_params=params,
            workspace_id=str(params.get("workspace_id") or ""),
        )
        governance = decision.to_dict()

        if decision.is_blocked:
            logger.warning("Director governance blocked %s: %s", action, decision.reason)
            return {"success": False, "blocked": True, "reason": decision.reason, "governance": governance}

        if decision.needs_escalation:
            logger.warning("Director governance escalated %s", action)
            return {
                "ok": False,
                "success": False,
                "escalated": True,
                "reason": decision.reason,
                "governance": governance,
            }

        # Fail closed unless the Director explicitly confirms approval. A
        # missing or unavailable decision is not implicit consent.
        if not decision.is_approved:
            logger.warning("Director approval not confirmed for %s", action)
            return {
                "ok": False,
                "success": False,
                "governance_unverified": True,
                "error": "director_approval_not_confirmed",
                "reason": decision.reason or "Director returned no confirmed approval",
                "governance": governance,
            }

        try:
            if action in _SUPPORTED_ACTIONS:
                db = getattr(condition_engine, "supabase", None)
                if db is None:
                    return {
                        "ok": False,
                        "success": False,
                        "execution_unavailable": True,
                        "error": "durable_execution_ledger_unavailable",
                        "governance": governance,
                    }
                ledger = ExecutionLedger(db=db, allow_in_memory=False)
                executor = ExternalActionExecutor(ledger)
                decision_id = str(getattr(plan, "decision_id", "") or "")
                idempotency_key = ExecutionLedger.make_idempotency_key(
                    "condition", str(brand_id), action, decision_id,
                    str(params.get("duration_posts", 0)),
                    str(params.get("content_mix_change", "")),
                )

                async def perform_content_mutation():
                    if action == "increase_similar_content":
                        return await content_engine.boost_content(
                            brand_id=brand_id,
                            factor=params.get("content_mix_change", 0.20),
                            duration_posts=params.get("duration_posts", 7),
                        )
                    if action == "reduce_underperforming_content":
                        return await content_engine.reduce_content(
                            brand_id=brand_id,
                            factor=params.get("content_mix_change", -0.20),
                            duration_posts=params.get("duration_posts", 7),
                        )
                    return await content_engine.safe_mode(
                        brand_id=brand_id,
                        duration_posts=params.get("duration_posts", 3),
                    )

                if not params.get("workspace_id"):
                    return {"ok": False, "success": False, "error": "workspace_id_required_for_governed_execution"}

                result = await executor.execute(
                    workspace_id=str(params.get("workspace_id") or ""),
                    action=f"condition.{action}",
                    idempotency_key=idempotency_key,
                    provider="content_engine",
                    operation=perform_content_mutation,
                    metadata={
                        "brand_id": brand_id,
                        "decision_id": decision_id,
                        "correlation_id": str(params.get("correlation_id") or ""),
                        "risk": str(getattr(plan, "risk", "low")),
                        "confidence": float(getattr(plan, "confidence", 0.5) or 0.5),
                    },
                )
                if result.get("status") == "uncertain":
                    result["reconciliation_required"] = True
            else:
                return {
                    "ok": False,
                    "success": False,
                    "unsupported": True,
                    "action": action,
                    "error": f"no_executor_for_action:{action}",
                    "governance": governance,
                }

            if isinstance(result, dict):
                if result.get("status") == "succeeded" and result.get("provider_object_id"):
                    result["ok"] = True
                    result["success"] = True
                elif result.get("status") == "succeeded":
                    result["ok"] = False
                    result["success"] = False
                    result["status"] = "uncertain"
                    result["reconciliation_required"] = True
                    result["error"] = result.get("error") or "succeeded_status_missing_provider_object_id"
                elif result.get("status") in {"uncertain", "in_progress"}:
                    result["ok"] = False
                    result["success"] = False
                    result["reconciliation_required"] = result.get("status") == "uncertain"
                elif "ok" not in result:
                    result["ok"] = bool(result.get("success", False))
                result["governance"] = governance
            return result
        except Exception as exc:
            return {"success": False, "error": str(exc)}

    condition_engine.set_action_executor(director_governed_executor)
    logger.info("Condition Engine bound to Director governance")


__all__ = ["bind_condition_engine_with_director_governance"]
