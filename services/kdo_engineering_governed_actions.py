"""Director-authorized Action Kernel bridge for consequential engineering actions.

Director is the orchestration authority. The bridge accepts an explicit Director
approval or an already-issued DecisionGate decision, optionally records governance
deliberation as advisory evidence, then submits the action through the
registered Action Kernel contract. governance is never invoked by default and its
approval is never required.

The function name is retained for compatibility with existing callers. DecisionGate
remains the independent authorization authority and Action Kernel remains the
governed execution boundary. The bridge accepts only an already-issued,
freshly revalidated Director DecisionGate decision whose persisted binding
references the durable Director approval record and matches tenant, workspace,
task and action. Caller booleans, free-form approver strings, governance output,
local events and unverified decision ids are never authorization.
Production deployments must provide the authoritative durable Action Kernel.
"""
from __future__ import annotations

import inspect
from typing import Any, Callable, Mapping

from services.kdo_engineering_team_events import TeamEventStore
from services.kdo_engineering_receipts import build_durable_action_receipt_verifier


class GovernedEngineeringActionError(RuntimeError):
    """Raised when governance or execution evidence is incomplete."""


def _nonempty(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _decision_value(decision: Any, key: str, default: Any = None) -> Any:
    if isinstance(decision, Mapping):
        return decision.get(key, default)
    return getattr(decision, key, default)


def _approved(decision: Any) -> bool:
    # Advisory only: read the governance adapter's explicit boolean, never treat it
    # as authorization.
    return _decision_value(decision, "is_approved", False) is True


async def execute_governed_engineering_action(
    *,
    task: Mapping[str, Any],
    action_type: str,
    parameters: Mapping[str, Any],
    agent_id: str,
    tool_name: str,
    objective: str,
    action_kernel: Any,
    event_store: TeamEventStore | None = None,
    director_approved: bool = False,
    director_approved_by: str = "",
    director_decision_id: str | None = None,
    governance_deliberate: Callable[..., Any] | None = None,
    receipt_verifier: Callable[[Mapping[str, Any], Mapping[str, Any]], Any] | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Authorize and execute one action through real KDO boundaries.

    Director authorization is mandatory. Pass an already-issued
    `director_decision_id` that resolves to a fresh, persisted DecisionGate
    record with a valid Director-handoff binding for this exact tenant,
    workspace, task and action. The bridge never mints authority from
    `director_approved`, `director_approved_by`, or a governance response.
    Those legacy arguments cannot independently authorize execution.

    `governance_deliberate` is optional. If provided, its output is recorded as
    advisory evidence only; a governance denial or failure never blocks a
    separately Director-authorized action. The bridge never invokes governance by default.
    Action Kernel performs atomic, one-intent DecisionGate consumption immediately
    before the consequential handler and retains its execution ledger boundary.
    """
    required_scope = ("tenant_id", "workspace_id", "task_id")
    if any(not _nonempty(task.get(key)) for key in required_scope):
        raise GovernedEngineeringActionError("complete_task_scope_required")
    if not all(_nonempty(value) for value in (action_type, agent_id, tool_name, objective)):
        raise GovernedEngineeringActionError("action_agent_tool_and_objective_required")
    if not isinstance(parameters, Mapping):
        raise GovernedEngineeringActionError("action_parameters_must_be_mapping")
    if action_kernel is None or not callable(getattr(action_kernel, "execute", None)):
        raise GovernedEngineeringActionError("action_kernel_not_configured")

    contract = action_kernel.get_contract_metadata(action_type) if callable(
        getattr(action_kernel, "get_contract_metadata", None)
    ) else None
    if not isinstance(contract, Mapping):
        raise GovernedEngineeringActionError("registered_action_contract_required")

    scoped_params = dict(parameters)
    # Decision identity is never accepted from model/caller parameters.
    scoped_params.pop("decision_id", None)
    # These identity fields are set by the bridge, not caller-overridable values.
    scoped_params.update({
        "tenant_id": task["tenant_id"],
        "workspace_id": task["workspace_id"],
        "task_id": task["task_id"],
        "agent_id": agent_id,
        "tool_name": tool_name,
    })
    decision_action = str(contract.get("decision_action") or action_type).strip()
    if not decision_action:
        raise GovernedEngineeringActionError("decision_action_not_configured")

    if event_store is not None:
        event_store.append(
            task_id=task["task_id"], tenant_id=task["tenant_id"],
            workspace_id=task["workspace_id"], event_type="governed_action_proposed",
            actor_id=agent_id,
            payload={"action_type": action_type, "tool_name": tool_name,
                     "objective": objective, "authority": "director_orchestration"},
        )

    supplied_decision = str(director_decision_id or "").strip()
    # A caller-provided boolean and approver string are not Director authority.
    # The bridge now requires an already-issued, persisted DecisionGate decision
    # bound to a durable Director approval reference.
    if not supplied_decision:
        reason = (
            "director_decision_id_required"
            if director_approved is True or str(director_approved_by or "").strip()
            else "director_authorization_required"
        )
        if event_store is not None:
            event_store.append(
                task_id=task["task_id"], tenant_id=task["tenant_id"],
                workspace_id=task["workspace_id"], event_type="governed_action_denied",
                actor_id=agent_id, payload={"reason": reason, "action_type": action_type},
            )
        raise GovernedEngineeringActionError(reason)

    # governance deliberation is optional advisory input. A denial or failure is
    # recorded for audit but never blocks a Director-authorized action.
    governance_decision_id = ""
    governance_advisory: dict[str, Any] | None = None
    if governance_deliberate is not None:
        try:
            advisory = governance_deliberate(
                action_name=action_type,
                source_engine="kdo_engineering_vertical",
                description=objective,
                proposal_type="software_engineering",
                metadata={
                    "tenant_id": task["tenant_id"], "workspace_id": task["workspace_id"],
                    "task_id": task["task_id"], "agent_id": agent_id,
                    "tool_name": tool_name, "contract_risk_level": contract.get("risk_level"),
                },
                action_params=scoped_params,
            )
            if inspect.isawaitable(advisory):
                advisory = await advisory
            governance_decision_id = str(_decision_value(advisory, "decision_id") or "").strip()
            governance_advisory = {
                "approved": _approved(advisory),
                "blocked": _decision_value(advisory, "is_blocked", False) is True,
                "needs_escalation": _decision_value(advisory, "needs_escalation", False) is True,
                "decision_id": governance_decision_id or None,
            }
        except Exception as exc:
            governance_advisory = {"error": type(exc).__name__}

    gate = getattr(action_kernel, "decision_gate", None)
    if gate is None or not callable(getattr(gate, "require_for_action", None)):
        raise GovernedEngineeringActionError("decision_gate_required")

    effective_idempotency_key = idempotency_key or (
        f"engineering:{task['tenant_id']}:{task['workspace_id']}:"
        f"{task['task_id']}:{action_type}"
    )
    # Match ActionKernel's stable ActionIntent identity so an exact retry can
    # replay its own consumed approval, but no other intent can reuse it.
    import hashlib
    consumption_key = "act_" + hashlib.sha256(
        f"{task['workspace_id']}|{effective_idempotency_key}".encode()
    ).hexdigest()[:24]

    try:
        decision = gate.require_for_action(
            supplied_decision,
            action_name=decision_action,
            workspace_id=task["workspace_id"],
            fresh=True,
            parameters=scoped_params,
            consumption_key=consumption_key,
        )
    except Exception as exc:
        raise GovernedEngineeringActionError("director_decision_not_authorized") from exc

    from core.decision_gate import DecisionSource
    if getattr(decision, "source", None) is not DecisionSource.DIRECTOR_AUTO:
        raise GovernedEngineeringActionError("director_decision_source_invalid")
    decision_metadata = getattr(decision, "metadata", {}) or {}
    binding = decision_metadata.get("decision_binding")
    if not isinstance(binding, Mapping):
        raise GovernedEngineeringActionError("durable_director_approval_binding_required")
    bound_approver = str(binding.get("approved_by") or "").strip()
    bound_approval_id = str(binding.get("director_approval_id") or "").strip()
    if (
        binding.get("kind") != "director_handoff"
        or binding.get("action_name") != decision_action
        or binding.get("workspace_id") != task["workspace_id"]
        or not bound_approval_id
        or not bound_approver
        or str(decision_metadata.get("tenant_id") or "") != task["tenant_id"]
        or str(decision_metadata.get("task_id") or "") != task["task_id"]
    ):
        raise GovernedEngineeringActionError("durable_director_approval_binding_mismatch")
    supplied_approver = str(director_approved_by or "").strip()
    if supplied_approver and supplied_approver != bound_approver:
        raise GovernedEngineeringActionError("director_approver_identity_mismatch")
    approver = bound_approver
    decision_id = supplied_decision

    if event_store is not None:
        event_store.append(
            task_id=task["task_id"], tenant_id=task["tenant_id"],
            workspace_id=task["workspace_id"], event_type="governed_action_approved",
            actor_id=approver or "director",
            payload={
                "decision_id": decision_id,
                "governance_decision_id": governance_decision_id or None,
                "governance_advisory": governance_advisory,
                "action_type": action_type,
                "authority": "director",
                "scope": {key: task[key] for key in required_scope},
            },
        )

    try:
        result = await action_kernel.execute(
            workspace_id=task["workspace_id"], action_type=action_type,
            parameters=scoped_params, risk_level=str(contract.get("risk_level") or "low"),
            decision_id=decision_id,
            correlation_id=f"engineering:{task['task_id']}:{action_type}",
            idempotency_key=effective_idempotency_key,
            source="kdo_engineering_vertical",
            metadata={"tenant_id": task["tenant_id"], "task_id": task["task_id"],
                      "agent_id": agent_id, "tool_name": tool_name,
                      "decision_id": decision_id,
                      "director_approved_by": approver or None,
                      "governance_decision_id": governance_decision_id or None,
                      "governance_advisory": governance_advisory},
        )
    except Exception as exc:
        if event_store is not None:
            event_store.append(task_id=task["task_id"], tenant_id=task["tenant_id"],
                workspace_id=task["workspace_id"], event_type="governed_action_execution_error",
                actor_id=agent_id, payload={"decision_id": decision_id, "error_type": type(exc).__name__})
        raise GovernedEngineeringActionError("action_kernel_execution_failed") from exc

    # Success requires terminal kernel status plus authoritative identifiers.
    # Missing receipt identity is treated as uncertain, never success.
    valid_receipt = (
        isinstance(result, Mapping)
        and result.get("status") == "succeeded"
        and _nonempty(result.get("execution_id"))
        and _nonempty(result.get("intent_id"))
    )
    if not valid_receipt:
        if event_store is not None:
            event_store.append(task_id=task["task_id"], tenant_id=task["tenant_id"],
                workspace_id=task["workspace_id"], event_type="governed_action_receipt_unverified",
                actor_id=agent_id, payload={"decision_id": decision_id,
                    "kernel_status": result.get("status") if isinstance(result, Mapping) else "invalid_result",
                    "reconciliation_required": True})
        return {"status": "uncertain", "ok": False, "decision_id": decision_id,
                "governance_decision_id": governance_decision_id or None,
                "governance_advisory": governance_advisory,
                "reconciliation_required": True, "reason": "authoritative_execution_receipt_required",
                "kernel_result": dict(result) if isinstance(result, Mapping) else {}}

    receipt = {"execution_id": result["execution_id"], "intent_id": result["intent_id"],
               "status": result["status"], "action_type": result.get("action_type", action_type)}
    # ActionKernel response identifiers are not, by themselves, proof that the
    # authoritative ledger contains a matching terminal record. Require an
    # injected verifier backed by the canonical ledger/read API before success.
    if receipt_verifier is None and getattr(action_kernel, "db", None) is not None:
        # Use the kernel's own configured database for authoritative read-back.
        # In-memory/test kernels intentionally have no implicit verifier.
        receipt_verifier = build_durable_action_receipt_verifier(action_kernel.db)
    if receipt_verifier is None:
        verified = False
        verification_reason = "authoritative_receipt_verifier_not_configured"
    else:
        try:
            verified_value = receipt_verifier(
                {"tenant_id": task["tenant_id"], "workspace_id": task["workspace_id"],
                 "task_id": task["task_id"], "decision_id": decision_id, "action_type": action_type},
                receipt,
            )
            if inspect.isawaitable(verified_value):
                verified_value = await verified_value
            verified = verified_value is True
            verification_reason = "authoritative_receipt_not_confirmed"
        except Exception as exc:
            verified = False
            verification_reason = "authoritative_receipt_verification_failed:" + type(exc).__name__
    if not verified:
        if event_store is not None:
            event_store.append(task_id=task["task_id"], tenant_id=task["tenant_id"],
                workspace_id=task["workspace_id"], event_type="governed_action_receipt_unverified",
                actor_id=agent_id, payload={"decision_id": decision_id, "receipt": receipt,
                                            "reason": verification_reason,
                                            "reconciliation_required": True})
        return {"status": "uncertain", "ok": False, "decision_id": decision_id,
                "governance_decision_id": governance_decision_id or None,
                "governance_advisory": governance_advisory,
                "receipt": receipt, "reconciliation_required": True,
                "reason": verification_reason, "kernel_result": dict(result)}
    if event_store is not None:
        event_store.append(task_id=task["task_id"], tenant_id=task["tenant_id"],
            workspace_id=task["workspace_id"], event_type="governed_action_receipt_verified",
            actor_id="authoritative_receipt_verifier", payload={"decision_id": decision_id,
                "receipt": receipt, "receipt_authority": "verified_by_configured_canonical_adapter"})
    return {"status": "succeeded", "ok": True, "decision_id": decision_id,
            "governance_decision_id": governance_decision_id or None,
            "governance_advisory": governance_advisory,
            "receipt": receipt, "receipt_verified": True, "kernel_result": dict(result)}
