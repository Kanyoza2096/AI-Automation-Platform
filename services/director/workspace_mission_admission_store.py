"""Policy-controlled persistence for workspace-native Director mission admission."""
from __future__ import annotations

import asyncio
import json
from typing import Any, Mapping

from .scheduled_mission_admission import (
    build_workspace_mission_plan,
    evaluate_scheduled_mission_admission,
)
from .workspace_admission_policy_store import WorkspaceAdmissionPolicyStore


def _rpc_payload(response: Any) -> dict[str, Any] | None:
    value = getattr(response, "data", None)
    if isinstance(value, list):
        value = value[0] if value else None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return None
    return dict(value) if isinstance(value, Mapping) else None


class WorkspaceMissionAdmissionStore:
    """Runs the pure policy evaluator, then invokes the atomic service-role RPC."""

    def __init__(self, supabase: Any):
        if supabase is None:
            raise ValueError("workspace_mission_admission_storage_unavailable")
        self.supabase = supabase

    async def admit_if_pre_authorised(
        self, *, workspace_id: str, proposal: Mapping[str, Any],
        action_type: str = "scheduled_content_research",
    ) -> dict[str, Any]:
        policy_record = await WorkspaceAdmissionPolicyStore(self.supabase).get(workspace_id)
        if policy_record is None:
            return {
                "persisted": False,
                "decision": "blocked",
                "reason": "workspace_admission_policy_missing",
                "automatic_admission": False,
            }

        decision = evaluate_scheduled_mission_admission(
            workspace_id=workspace_id,
            proposal=proposal,
            policy=policy_record["policy"],
            action_type=action_type,
        )
        if decision.get("decision") != "auto_admit":
            return {
                "persisted": False,
                **decision,
            }

        plan = build_workspace_mission_plan(
            workspace_id=workspace_id,
            proposal=proposal,
            admission_decision=decision,
        )
        response = await asyncio.to_thread(
            lambda: self.supabase.rpc(
                "persist_director_workspace_mission_admission",
                {
                    "p_workspace_id": workspace_id,
                    "p_proposal_id": str(proposal["proposal_id"]),
                    "p_policy_revision": int(policy_record["revision"]),
                    "p_plan": plan,
                },
            ).execute()
        )
        result = _rpc_payload(response)
        if not result:
            raise RuntimeError("workspace_mission_admission_receipt_unconfirmed")
        if result.get("persisted") is not True:
            error = str(result.get("error") or "workspace_mission_admission_not_persisted")
            if error == "workspace_admission_policy_not_current_or_not_authorised":
                raise RuntimeError("workspace_admission_policy_revision_changed")
            raise ValueError(error)
        return {
            **result,
            "decision": decision["decision"],
            "approval_mode": decision["approval_mode"],
            "execution_authority_granted": False,
            "external_action_authority_granted": False,
        }


__all__ = ["WorkspaceMissionAdmissionStore"]
