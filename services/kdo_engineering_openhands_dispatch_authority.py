"""Director-authorized handoff of an engineering task to OpenHands Cloud.

Phase 3 of the KDO engineering vertical. It introduces no second authority model.
The handoff rides the existing canonical chain:

    durable plan review (human reviewer)
      -> Director DecisionGate decision bound to the approved plan digest and the
         immutable base revision
      -> Action Kernel governed action (one contract, consumed once)
      -> authoritative execution receipt
      -> OpenHandsDispatchService (already merged, PR #942)

Two public entry points:

``intake_engineering_need_from_mission``
    Turn one persisted Director mission task into a scoped Engineering Vertical
    task. Scope and content are read from the Director's own persisted records, so
    a caller payload can never supply repository, branch, identity, tenant,
    workspace, plan or authority. The created task is ``PROPOSED`` and therefore
    grants nothing.

``authorize_and_dispatch``
    Hand an already plan-approved engineering task to OpenHands Cloud, but only
    when the Director authorization contract above authorizes exactly this task
    revision. Advisory recommendations (AI Brain, cognition, model proposals,
    Council) are refused before any store read.

Preserved invariants: provider output is untrusted evidence. Nothing here
completes a task, approves a plan, verifies work, publishes, merges, deploys or
grants authority, and no configuration is activated - ``KDO_OPENHANDS_CLOUD_ENABLED``
stays off unless an operator turns it on elsewhere.

Scope is KDO's single identifier: ``tenant_id`` *is* ``workspace_id``. There is no
separate tenant id and no tenant registry. Every entry point resolves one value,
fails closed on a missing workspace, refuses a supplied tenant that differs from
it, and re-checks the invariant on the persisted task and on the derived dispatch
scope before any provider call.
"""
from __future__ import annotations

import hashlib
import uuid
from typing import Any, Mapping

from services.kdo_engineering_openhands_cloud import (
    OpenHandsCloudError,
    trusted_scope_from_task,
)
from services.kdo_engineering_openhands_dispatch import OpenHandsDispatchError
from services.kdo_engineering_phase16_2 import Phase162Error
from services.kdo_engineering_task_repository import (
    EngineeringTaskConflict,
    EngineeringTaskNotFound,
    EngineeringTaskScopeError,
)
from services.kdo_engineering_vertical_contracts import (
    EngineeringTaskContract,
    EngineeringTaskStatus,
)

# The Action Kernel action name. It is the DecisionGate action name as well, so a
# decision minted for anything else can never authorize this handoff.
OPENHANDS_DISPATCH_ACTION_TYPE = "kdo_engineering_openhands_dispatch"
# Workflow authorization action checked through the existing workflow gate.
DISPATCH_WORKFLOW_ACTION = "dispatch_openhands_task"
DEFAULT_AGENT_ID = "kdo-engineering-openhands-dispatch"
DEFAULT_TOOL_NAME = "openhands-cloud-dispatch"

AUTHORITY_SOURCE_DIRECTOR = "director_authorization"
ADVISORY_AUTHORITY_SOURCES = frozenset(
    {
        "advisory_recommendation",
        "intelligence_brain_recommendation",
        "cognition_recommendation",
        "model_proposal",
        "model_inference",
        "council_decision",
        "operator_proposal",
    }
)

# Stable reason codes. They are a contract for operators and tests.
ADVISORY_AUTHORITY_REJECTED = "openhands_dispatch_advisory_authority_rejected"
AUTHORITY_SOURCE_REQUIRED = "openhands_dispatch_authority_source_required"
SCOPE_REQUIRED = "openhands_dispatch_scope_required"
SERVICE_UNAVAILABLE = "openhands_dispatch_service_unavailable"
PROVIDER_DISABLED = "openhands_cloud_provider_disabled"
WORKFLOW_AUTHORIZATION_DENIED = "openhands_dispatch_workflow_authorization_denied"
TASK_NOT_FOUND = "openhands_dispatch_task_not_found"
DURABLE_PLAN_APPROVAL_REQUIRED = "openhands_dispatch_durable_plan_approval_required"
DURABLE_PLAN_APPROVAL_MISMATCH = "openhands_dispatch_durable_plan_approval_mismatch"
CONTRACT_NOT_REGISTERED = "openhands_dispatch_contract_not_registered"
CONTRACT_SERVICE_MISMATCH = "openhands_dispatch_contract_service_mismatch"
DECISION_GATE_REQUIRED = "openhands_dispatch_decision_gate_required"
RECEIPT_VERIFIER_REQUIRED = "openhands_dispatch_receipt_verifier_required"
DECISION_BINDING_FAILED = "openhands_dispatch_decision_binding_failed"
DIRECTOR_AUTHORIZATION_NOT_ACCEPTED = "openhands_dispatch_director_authorization_not_accepted"
RECEIPT_NOT_VERIFIED = "openhands_dispatch_receipt_not_verified"
SCOPE_MISMATCH = "openhands_dispatch_scope_mismatch"
TENANT_WORKSPACE_MISMATCH = "openhands_dispatch_tenant_workspace_mismatch"
TENANT_WORKSPACE_INVARIANT_VIOLATED = (
    "openhands_dispatch_tenant_workspace_invariant_violated"
)
TASK_STATE_NOT_DISPATCHABLE = "openhands_dispatch_task_state_not_dispatchable"
DISPATCH_FAILED = "openhands_dispatch_failed_before_provider_mutation"
AUTHORITY_CLAIM_REJECTED = "openhands_dispatch_authority_claim_rejected"
OUTCOME_UNCERTAIN = "openhands_dispatch_outcome_uncertain"
MISSION_TASK_NOT_FOUND = "director_mission_task_not_found"
MISSION_TASK_SCOPE_MISMATCH = "director_mission_task_scope_mismatch"
MISSION_TASK_CRITERIA_REQUIRED = "director_mission_task_acceptance_criteria_required"
MISSION_TASK_OBJECTIVE_REQUIRED = "director_mission_task_objective_required"
INTAKE_CONFLICT = "director_need_intake_conflict"

_MAX_SCOPE_CHARS = 256
_MAX_OBJECTIVE_CHARS = 4000
_MAX_CRITERIA = 20
_SENTINEL_ACTOR = "authenticated_user"


def _blocked(reason: str, *, missing_contract: str | None = None, **extra: Any) -> dict[str, Any]:
    """A documented blocked state. Nothing was read from or sent to the provider."""
    return {
        "status": "blocked",
        "dispatched": False,
        "provider_called": False,
        "blocked_reason": reason,
        "missing_contract": missing_contract,
        **extra,
        "dispatch_authorized": False,
        "execution_authority_granted": False,
        "publish_authorized": False,
        "authoritative": False,
        "verification_status": "not_verified",
        "task_lifecycle_modified": False,
    }


def _valid_identity(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and len(value.strip()) <= _MAX_SCOPE_CHARS
        and value.strip() != _SENTINEL_ACTOR
    )


def _valid_scope(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and len(value.strip()) <= _MAX_SCOPE_CHARS
    )


def _resolve_tenant_scope(
    *, tenant_id: Any, workspace_id: Any
) -> tuple[str | None, str | None, dict[str, Any] | None]:
    """Resolve KDO's single scope identifier: ``tenant_id`` *is* ``workspace_id``.

    KDO has one identifier and no separate tenant registry, so a missing
    workspace fails closed and any supplied tenant that differs from it fails
    closed too. A caller may omit ``tenant_id``; it is then the workspace id.
    """
    if not _valid_scope(workspace_id):
        return None, None, _blocked(SCOPE_REQUIRED, missing_contract="workspace scope")
    resolved_workspace = workspace_id.strip()
    if tenant_id is None:
        return resolved_workspace, resolved_workspace, None
    if not _valid_scope(tenant_id):
        return None, None, _blocked(SCOPE_REQUIRED, missing_contract="tenant scope")
    resolved_tenant = tenant_id.strip()
    if resolved_tenant != resolved_workspace:
        return (
            None,
            None,
            _blocked(
                TENANT_WORKSPACE_MISMATCH,
                missing_contract="tenant_id == workspace_id (KDO has one scope identifier)",
                tenant_id=resolved_tenant,
                workspace_id=resolved_workspace,
            ),
        )
    return resolved_tenant, resolved_workspace, None


# ---------------------------------------------------------------------------
# 1. Intake: Director engineering need -> scoped Engineering Vertical task
# ---------------------------------------------------------------------------


def _normalize_criteria(value: Any) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    criteria: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            continue
        text = item.strip()
        if not text or text in seen:
            continue
        seen.add(text)
        criteria.append(text[:500])
        if len(criteria) >= _MAX_CRITERIA:
            break
    return tuple(criteria)


def engineering_task_from_mission_task(
    *,
    mission_task: Mapping[str, Any],
    mission_id: str,
    tenant_id: str | None,
    workspace_id: str,
    actor_id: str,
) -> dict[str, Any]:
    """Build (do not persist) the scoped engineering task for one mission task.

    Only the documented mission-task payload keys are read. Any repository,
    branch, plan or authority field a payload happens to carry is ignored: those
    must arrive later through the verified binding and plan-review records.
    """
    if not _valid_identity(actor_id):
        return _blocked(SCOPE_REQUIRED, missing_contract="authenticated Director intake actor")
    if not _valid_scope(mission_id):
        return _blocked(SCOPE_REQUIRED, missing_contract="mission scope")
    resolved_tenant, resolved_workspace, blocked = _resolve_tenant_scope(
        tenant_id=tenant_id, workspace_id=workspace_id
    )
    if blocked is not None:
        return blocked
    row = mission_task if isinstance(mission_task, Mapping) else {}
    payload = row.get("payload")
    if not isinstance(payload, Mapping):
        return _blocked(MISSION_TASK_SCOPE_MISMATCH, missing_contract="persisted mission task payload")
    # Re-assert the scope the store already enforced, so a caller that bypassed
    # the canonical loader cannot widen it.
    if (
        str(row.get("workspace_id") or "") != resolved_workspace
        or str(row.get("scope_type") or "") != "workspace"
        or str(payload.get("workspace_id") or "") != resolved_workspace
        or str(payload.get("scope_type") or "") != "workspace"
        or str(payload.get("mission_id") or "") != mission_id.strip()
    ):
        return _blocked(MISSION_TASK_SCOPE_MISMATCH, missing_contract="mission task in exact workspace scope")

    objective = str(payload.get("description") or payload.get("title") or "").strip()
    if not objective:
        return _blocked(MISSION_TASK_OBJECTIVE_REQUIRED, missing_contract="mission task objective")
    criteria = _normalize_criteria(payload.get("success_criteria"))
    if not criteria:
        return _blocked(
            MISSION_TASK_CRITERIA_REQUIRED,
            missing_contract="mission task success criteria",
        )

    mission_task_id = str(row.get("id") or "").strip()
    if not mission_task_id:
        return _blocked(MISSION_TASK_SCOPE_MISMATCH, missing_contract="persisted mission task id")
    provenance = {
        "origin": "director_mission",
        "intake_source": "director_engineering_need",
        "mission_id": mission_id.strip(),
        "mission_task_id": mission_task_id,
        "intake_actor": actor_id.strip(),
    }
    capability = payload.get("capability")
    if isinstance(capability, str) and capability.strip():
        provenance["capability"] = capability.strip()[:128]
    sector = payload.get("sector")
    if isinstance(sector, str) and sector.strip():
        provenance["sector"] = sector.strip()[:128]

    # Deterministic identity keeps repeated intake idempotent: the durable task
    # repository is unique on (tenant, workspace, idempotency_key) and returns the
    # existing row only when the whole contract fingerprint matches.
    task_uuid = uuid.uuid5(
        uuid.NAMESPACE_URL,
        f"kdo:engineering:director-need:{resolved_tenant}:{resolved_workspace}:"
        f"{mission_id.strip()}:{mission_task_id}",
    )
    task = EngineeringTaskContract(
        task_id=task_uuid.hex,
        # KDO has one scope identifier: the persisted task keeps them equal.
        tenant_id=resolved_tenant,
        workspace_id=resolved_workspace,
        objective=objective[:_MAX_OBJECTIVE_CHARS],
        acceptance_criteria=criteria,
        idempotency_key=(
            f"director-engineering-need:{resolved_tenant}:{resolved_workspace}:"
            f"{mission_id.strip()}:{mission_task_id}"
        ),
        status=EngineeringTaskStatus.PROPOSED,
        metadata=provenance,
    )
    return {
        "status": "proposed",
        "task": task,
        "provenance": provenance,
        "dispatch_authorized": False,
        "execution_authority_granted": False,
        "publish_authorized": False,
        "authoritative": False,
        "verification_status": "not_verified",
    }


async def intake_engineering_need_from_mission(
    *,
    store: Any,
    tasks_repo: Any,
    mission_id: str,
    task_id: str,
    workspace_id: str,
    actor_id: str,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    """Read one mission task through the canonical Director store and propose it.

    ``store`` is the Director's own task store (``MissionRuntimeStore``). The
    scope comes from the store query, never from a caller field. ``tenant_id``
    defaults to ``workspace_id``, matching the Director request-context fallback.
    """
    if not _valid_identity(actor_id):
        return _blocked(SCOPE_REQUIRED, missing_contract="authenticated Director intake actor")
    if not _valid_scope(mission_id) or not _valid_scope(task_id):
        return _blocked(SCOPE_REQUIRED, missing_contract="mission/task scope")
    resolved_tenant, resolved_workspace, blocked = _resolve_tenant_scope(
        tenant_id=tenant_id, workspace_id=workspace_id
    )
    if blocked is not None:
        return blocked
    if not callable(getattr(store, "get_workspace_task", None)):
        return _blocked(
            MISSION_TASK_NOT_FOUND,
            missing_contract="Director MissionRuntimeStore.get_workspace_task",
        )
    if not callable(getattr(tasks_repo, "create", None)):
        return _blocked(
            MISSION_TASK_NOT_FOUND,
            missing_contract="durable engineering task repository",
        )
    try:
        row = await store.get_workspace_task(
            task_id=task_id.strip(),
            workspace_id=resolved_workspace,
            mission_id=mission_id.strip(),
        )
    except Exception:
        # Never surface driver/store text; the caller may retry.
        return _blocked(MISSION_TASK_NOT_FOUND, missing_contract="readable Director task store")
    if not isinstance(row, Mapping):
        return _blocked(MISSION_TASK_NOT_FOUND, missing_contract="persisted Director mission task")

    built = engineering_task_from_mission_task(
        mission_task=row,
        mission_id=mission_id,
        tenant_id=resolved_tenant,
        workspace_id=resolved_workspace,
        actor_id=actor_id,
    )
    if built.get("status") != "proposed":
        return built
    task: EngineeringTaskContract = built["task"]

    existing: EngineeringTaskContract | None = None
    try:
        existing = tasks_repo.get(
            task.task_id, tenant_id=task.tenant_id, workspace_id=task.workspace_id
        )
    except (EngineeringTaskNotFound, EngineeringTaskScopeError):
        existing = None
    except Exception:
        return _blocked(INTAKE_CONFLICT, missing_contract="readable engineering task repository")
    try:
        stored = tasks_repo.create(task)
    except EngineeringTaskConflict:
        return _blocked(INTAKE_CONFLICT, missing_contract="unique engineering task identity")
    except Exception:
        return _blocked(INTAKE_CONFLICT, missing_contract="durable engineering task repository")
    return {
        "status": "proposed",
        "intake_status": "existing" if existing is not None else "created",
        "task_id": stored.task_id,
        "tenant_id": stored.tenant_id,
        "workspace_id": stored.workspace_id,
        "task_status": stored.status.value,
        "task_revision": stored.revision,
        "task_fingerprint": stored.fingerprint(),
        "provenance": built["provenance"],
        "provider_called": False,
        "dispatch_authorized": False,
        "execution_authority_granted": False,
        "publish_authorized": False,
        "authoritative": False,
        "verification_status": "not_verified",
        "task_lifecycle_modified": False,
        "message": (
            "Engineering task proposed. Dispatch still requires an approved plan, a "
            "verified repository binding and the Director authorization contract."
        ),
    }


# ---------------------------------------------------------------------------
# 2. The Action Kernel contract that owns the handoff
# ---------------------------------------------------------------------------


def _provider_evidence(result: Mapping[str, Any]) -> dict[str, Any]:
    link = result.get("link") if isinstance(result.get("link"), Mapping) else {}
    return {
        "status": str(result.get("status") or ""),
        "provider": "openhands_cloud",
        "task_id": result.get("task_id"),
        "task_revision": result.get("task_revision"),
        "plan_digest": result.get("plan_digest"),
        "repository_full_name": result.get("repository_full_name"),
        "base_revision": result.get("base_revision"),
        "agent_loop_started": bool(result.get("agent_loop_started")),
        "start_task_id": link.get("start_task_id"),
        "app_conversation_id": link.get("app_conversation_id"),
        "sandbox_id": link.get("sandbox_id"),
        "start_task_status": link.get("start_task_status"),
        "correlation_id": link.get("correlation_id"),
        # Restated here: this projection is evidence, never an authority token.
        "dispatch_authorized": False,
        "execution_authority_granted": False,
        "publish_authorized": False,
        "authoritative": False,
        "verification_status": "not_verified",
    }


def _failed_handler_result(reason: str, *, reconciliation_required: bool) -> dict[str, Any]:
    return {
        "status": "uncertain" if reconciliation_required else "failed",
        "ok": False,
        "outcome": "uncertain" if reconciliation_required else "failed",
        "error": reason,
        "reconciliation_required": reconciliation_required,
        "provider": "openhands_cloud",
        "dispatch_authorized": False,
        "execution_authority_granted": False,
        "publish_authorized": False,
        "authoritative": False,
        "verification_status": "not_verified",
    }


def register_openhands_dispatch_contract(
    action_kernel: Any,
    dispatch_service: Any,
    *,
    action_type: str = OPENHANDS_DISPATCH_ACTION_TYPE,
) -> None:
    """Register the handoff as one high-risk, inline-with-decision action.

    The handler is only reachable after the Action Kernel revalidated and
    atomically consumed a fresh Director DecisionGate decision for this exact
    action and parameter digest. It receives tenant/workspace/task rebound by the
    bridge, and re-derives the provider scope from the durable task inside the
    merged dispatch service - no repository, branch or base revision is taken
    from the parameters for the actual call.
    """
    from services.action_kernel import ActionContract

    if action_kernel is None or not callable(getattr(action_kernel, "register", None)):
        raise ValueError("action_kernel_required")
    if dispatch_service is None or not callable(getattr(dispatch_service, "dispatch", None)):
        raise ValueError("openhands_dispatch_service_required")
    if action_type in action_kernel.registered_action_types():
        raise ValueError("openhands_dispatch_contract_already_registered")

    setattr(action_kernel, "_kdo_openhands_dispatch_service", dispatch_service)

    def dispatch_handler(parameters: Mapping[str, Any], _intent: Any) -> dict[str, Any]:
        tenant_id = str(parameters.get("tenant_id") or "").strip()
        workspace_id = str(parameters.get("workspace_id") or "").strip()
        task_id = str(parameters.get("task_id") or "").strip()
        actor_id = str(parameters.get("approved_by") or "").strip()
        try:
            result = dispatch_service.dispatch(
                task_id=task_id,
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                actor_id=actor_id,
                autorun=bool(parameters.get("autorun", True)),
            )
        except OpenHandsDispatchError as exc:
            return _failed_handler_result(
                exc.reason,
                reconciliation_required=bool(exc.reconciliation_required or exc.ambiguous),
            )
        except Exception:
            # An unexpected failure may have reached the provider. Never report
            # it as a clean failure that a retry could safely repeat.
            return _failed_handler_result(OUTCOME_UNCERTAIN, reconciliation_required=True)

        if any(
            result.get(key) is not False
            for key in (
                "dispatch_authorized",
                "execution_authority_granted",
                "publish_authorized",
                "authoritative",
            )
        ) or str(result.get("verification_status") or "") != "not_verified":
            # The merged service must never claim authority. A conversation may
            # already exist, so this is reconciled, never replayed blindly.
            return _failed_handler_result(AUTHORITY_CLAIM_REJECTED, reconciliation_required=True)

        evidence = _provider_evidence(result)
        if (
            evidence["plan_digest"] != parameters.get("plan_digest")
            or evidence["base_revision"] != parameters.get("base_revision")
            or evidence["repository_full_name"] != parameters.get("repository_full_name")
        ):
            # The task changed between authorization and execution. The provider
            # may hold a conversation the decision did not cover: uncertain, and
            # an operator reconciles.
            return _failed_handler_result(SCOPE_MISMATCH, reconciliation_required=True)
        object_id = evidence["app_conversation_id"] or evidence["start_task_id"]
        if not isinstance(object_id, str) or not object_id.strip():
            return _failed_handler_result(OUTCOME_UNCERTAIN, reconciliation_required=True)
        return {
            "status": "succeeded",
            "ok": True,
            "outcome": "succeeded",
            "provider": "openhands_cloud",
            "provider_object_id": object_id,
            "provider_request_id": evidence["start_task_id"],
            # Nested explicitly: the kernel's own status vocabulary owns the
            # top-level "status" key.
            "provider_evidence": evidence,
        }

    action_kernel.register(
        ActionContract(
            action_type=action_type,
            risk_level="high",
            required_parameters=(
                "tenant_id",
                "workspace_id",
                "task_id",
                "plan_digest",
                "base_revision",
                "approved_by",
            ),
            # High-risk external action: requires a fresh Director decision and is
            # executed at that same authorized boundary, exactly like
            # publish_content. Nothing here publishes, merges or deploys.
            requires_approval=True,
            inline_with_decision=True,
            decision_action=action_type,
            handler=dispatch_handler,
        )
    )


# ---------------------------------------------------------------------------
# 3. The Director-authorized handoff
# ---------------------------------------------------------------------------


def _dispatch_parameters(
    *,
    scope: Any,
    reviewer_id: str,
    autorun: bool,
    tenant_id: str,
    workspace_id: str,
    task_id: str,
    agent_id: str,
    tool_name: str,
) -> dict[str, Any]:
    """Canonical payload the Director decision is bound to."""
    return {
        "tenant_id": tenant_id,
        "workspace_id": workspace_id,
        "task_id": task_id,
        "agent_id": agent_id,
        "tool_name": tool_name,
        "plan_digest": scope.plan_digest,
        "base_revision": scope.base_revision,
        "repository_full_name": scope.repository_full_name,
        "approved_by": reviewer_id,
        "autorun": bool(autorun),
    }


def _dispatch_idempotency_key(
    *, tenant_id: str, workspace_id: str, task_id: str, plan_digest: str, base_revision: str
) -> str:
    return (
        f"kdo-openhands-dispatch:{tenant_id}:{workspace_id}:{task_id}:"
        f"{plan_digest}:{base_revision}"
    )


def _consumption_key(workspace_id: str, idempotency_key: str) -> str:
    return "act_" + hashlib.sha256(
        f"{workspace_id}|{idempotency_key}".encode("utf-8")
    ).hexdigest()[:24]


async def authorize_and_dispatch(
    *,
    workflow: Any,
    action_kernel: Any,
    openhands_service: Any,
    task_id: str,
    tenant_id: str | None,
    workspace_id: str,
    actor_id: str,
    authority_source: str = AUTHORITY_SOURCE_DIRECTOR,
    agent_id: str = DEFAULT_AGENT_ID,
    tool_name: str = DEFAULT_TOOL_NAME,
    autorun: bool = True,
    receipt_verifier: Any = None,
    event_store: Any = None,
) -> dict[str, Any]:
    """Hand one approved engineering task to OpenHands Cloud, once.

    Returns ``status="blocked"`` with an exact ``blocked_reason`` and
    ``missing_contract`` when the Director authorization contract cannot
    authorize this call. Advisory recommendations never reach a store read.
    """
    # 1. Intelligence is never authority.
    source = str(authority_source or "").strip()
    if not source:
        return _blocked(AUTHORITY_SOURCE_REQUIRED, missing_contract="authority_source")
    if source != AUTHORITY_SOURCE_DIRECTOR:
        if source in ADVISORY_AUTHORITY_SOURCES:
            return _blocked(
                ADVISORY_AUTHORITY_REJECTED,
                missing_contract="Director authorization contract (durable plan review + DecisionGate decision)",
                authority_source=source,
                advisory_never_authorizes_execution=True,
            )
        return _blocked(
            AUTHORITY_SOURCE_REQUIRED,
            missing_contract="authority_source=director_authorization",
            authority_source=source,
        )

    # 2. Scope and identity. KDO has one scope identifier: tenant_id IS
    #    workspace_id. A missing workspace, or any supplied tenant that differs
    #    from it, fails closed before anything is read.
    if not _valid_identity(actor_id):
        return _blocked(SCOPE_REQUIRED, missing_contract="authenticated Director actor")
    if not _valid_scope(task_id):
        return _blocked(SCOPE_REQUIRED, missing_contract="task scope")
    tenant_id, workspace_id, blocked = _resolve_tenant_scope(
        tenant_id=tenant_id, workspace_id=workspace_id
    )
    if blocked is not None:
        return blocked
    task_id = task_id.strip()
    actor_id = actor_id.strip()

    # 3. The merged dispatch service, enabled and contract-bound.
    if openhands_service is None:
        return _blocked(
            SERVICE_UNAVAILABLE,
            missing_contract="OpenHandsDispatchService (services/kdo_engineering_openhands_dispatch.py)",
        )
    if not bool(getattr(openhands_service, "enabled", False)):
        return _blocked(PROVIDER_DISABLED, missing_contract="KDO_OPENHANDS_CLOUD_ENABLED")

    # 4. Existing workflow authorization for the dispatch action.
    if workflow is None or not callable(getattr(workflow, "_require", None)):
        return _blocked(
            WORKFLOW_AUTHORIZATION_DENIED,
            missing_contract="KDOPhase162Workflow authorization gate",
        )
    try:
        workflow._require(actor_id, DISPATCH_WORKFLOW_ACTION, tenant_id, workspace_id)
    except Phase162Error:
        return _blocked(WORKFLOW_AUTHORIZATION_DENIED, missing_contract="authorized workflow actor")
    except Exception:
        return _blocked(WORKFLOW_AUTHORIZATION_DENIED, missing_contract="readable workflow authorization")

    # 5. The task, read from the durable store in the exact scope.
    try:
        task = workflow.tasks.get(task_id, tenant_id=tenant_id, workspace_id=workspace_id)
    except (EngineeringTaskNotFound, EngineeringTaskScopeError):
        return _blocked(TASK_NOT_FOUND, missing_contract="engineering task in exact tenant/workspace scope")
    except Exception:
        return _blocked(TASK_NOT_FOUND, missing_contract="readable engineering task store")

    # 6. The persisted task must itself honour the single-identifier invariant.
    #    A row whose tenant and workspace disagree was never valid KDO state.
    if str(task.tenant_id) != str(task.workspace_id):
        return _blocked(
            TENANT_WORKSPACE_INVARIANT_VIOLATED,
            missing_contract="persisted task with tenant_id == workspace_id",
            task_tenant_id=str(task.tenant_id),
            task_workspace_id=str(task.workspace_id),
        )

    # 7. Only a plan-approved task may be handed over. ``queued`` is refused for
    #    the same reason the merged service refuses it: that revision has already
    #    entered the internal build lane, so a second external execution would
    #    duplicate work.
    if task.status is not EngineeringTaskStatus.PLANNED:
        return _blocked(
            TASK_STATE_NOT_DISPATCHABLE,
            missing_contract="plan-approved task in the planned lifecycle state",
            task_status=task.status.value,
        )

    # 8. Trusted scope: approved plan digest/reviewer + verified GitHub binding +
    #    immutable base revision, all derived from persisted records.
    try:
        scope = trusted_scope_from_task(
            task, tenant_id=tenant_id, workspace_id=workspace_id, dispatchable=True
        )
    except OpenHandsCloudError as exc:
        return _blocked(exc.reason, missing_contract="approved plan and verified repository binding")
    if str(scope.tenant_id) != str(scope.workspace_id):
        return _blocked(
            TENANT_WORKSPACE_INVARIANT_VIOLATED,
            missing_contract="derived scope with tenant_id == workspace_id",
            task_tenant_id=str(scope.tenant_id),
            task_workspace_id=str(scope.workspace_id),
        )

    # 9. The durable plan review must agree with the task evidence.
    try:
        approval = workflow.workspaces.get_plan_review(
            task_id, tenant_id=tenant_id, workspace_id=workspace_id
        )
    except EngineeringTaskNotFound:
        return _blocked(
            DURABLE_PLAN_APPROVAL_REQUIRED,
            missing_contract="durable engineering plan review record",
        )
    except Exception:
        return _blocked(
            DURABLE_PLAN_APPROVAL_REQUIRED,
            missing_contract="readable durable plan review store",
        )
    reviewer_id = str(approval.get("reviewer_id") or "").strip()
    if (
        str(approval.get("decision") or "") != "approved"
        or str(approval.get("plan_digest") or "") != scope.plan_digest
        or reviewer_id != scope.plan_reviewed_by
        or not _valid_identity(reviewer_id)
    ):
        return _blocked(
            DURABLE_PLAN_APPROVAL_MISMATCH,
            missing_contract="durable plan approval matching the task's approved plan",
        )

    # 10. The governed execution boundary must exist and be bound to this service.
    contract = (
        action_kernel.get_contract_metadata(OPENHANDS_DISPATCH_ACTION_TYPE)
        if action_kernel is not None
        and callable(getattr(action_kernel, "get_contract_metadata", None))
        else None
    )
    if (
        not isinstance(contract, Mapping)
        or contract.get("action_type") != OPENHANDS_DISPATCH_ACTION_TYPE
        or contract.get("requires_approval") is not True
        or contract.get("inline_with_decision") is not True
        or str(contract.get("decision_action") or "") != OPENHANDS_DISPATCH_ACTION_TYPE
        or str(contract.get("risk_level") or "").lower() not in {"high", "critical"}
    ):
        return _blocked(
            CONTRACT_NOT_REGISTERED,
            missing_contract=(
                "ActionContract(kdo_engineering_openhands_dispatch, risk_level=high, "
                "requires_approval=True, inline_with_decision=True)"
            ),
        )
    if getattr(action_kernel, "_kdo_openhands_dispatch_service", None) is not openhands_service:
        return _blocked(
            CONTRACT_SERVICE_MISMATCH,
            missing_contract="dispatch contract registered for this dispatch service",
        )
    decision_gate = getattr(action_kernel, "decision_gate", None)
    if decision_gate is None or not callable(getattr(decision_gate, "require_for_action", None)):
        return _blocked(DECISION_GATE_REQUIRED, missing_contract="Director DecisionGate")
    if not callable(receipt_verifier):
        return _blocked(
            RECEIPT_VERIFIER_REQUIRED,
            missing_contract="authoritative Action Kernel receipt verifier",
        )

    # 11. Mint (or reuse) the Director decision for exactly this revision.
    from core.decision_gate import DecisionGate, DecisionSource
    from services.governed_decision_binding import resolve_or_mint_director_decision

    parameters = _dispatch_parameters(
        scope=scope,
        reviewer_id=reviewer_id,
        autorun=autorun,
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        task_id=task_id,
        agent_id=agent_id,
        tool_name=tool_name,
    )
    idempotency_key = _dispatch_idempotency_key(
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        task_id=task_id,
        plan_digest=scope.plan_digest,
        base_revision=scope.base_revision,
    )
    consumption_key = _consumption_key(workspace_id, idempotency_key)
    correlation_id = (
        f"director-openhands-dispatch:{tenant_id}:{workspace_id}:{task_id}:"
        f"{scope.plan_digest}:{scope.base_revision}"
    )
    try:
        decision = resolve_or_mint_director_decision(
            decision_gate,
            director_approval_id=(
                f"engineering-openhands-dispatch:{tenant_id}:{workspace_id}:{task_id}:"
                f"{scope.plan_digest}:{scope.base_revision}:{reviewer_id}"
            ),
            workspace_id=workspace_id,
            action_name=OPENHANDS_DISPATCH_ACTION_TYPE,
            approved=True,
            approved_by=reviewer_id,
            source=DecisionSource.DIRECTOR_AUTO,
            risk_level="high",
            reason=f"approved_engineering_plan:{scope.plan_digest}",
            parameter_digest=DecisionGate.canonical_parameter_digest(parameters),
            consumption_key=consumption_key,
            correlation_id=correlation_id,
            metadata={
                "tenant_id": tenant_id,
                "task_id": task_id,
                "plan_digest": scope.plan_digest,
                "base_revision": scope.base_revision,
                "repository_full_name": scope.repository_full_name,
                "approval_record_source": "durable_engineering_plan_review",
            },
        )
    except Exception:
        # An exact replay finds its own already-consumed decision. Reuse it here
        # and let the Action Kernel revalidate the parameter digest and the
        # consumption key: a different intent can never reuse this approval.
        existing = None
        find = getattr(decision_gate, "find_by_correlation", None)
        if callable(find):
            try:
                existing = find(correlation_id, workspace_id=workspace_id)
            except Exception:
                existing = None
        if (
            existing is None
            or str(getattr(existing, "action_name", "") or "") != OPENHANDS_DISPATCH_ACTION_TYPE
            or str(getattr(existing, "workspace_id", "") or "") not in {workspace_id, "platform"}
        ):
            return _blocked(DECISION_BINDING_FAILED, missing_contract="Director decision binding")
        decision = existing

    # 12. Execute through the existing Action Kernel boundary.
    from services.kdo_engineering_governed_actions import (
        execute_council_governed_engineering_action,
    )

    try:
        result = await execute_council_governed_engineering_action(
            task={"tenant_id": tenant_id, "workspace_id": workspace_id, "task_id": task_id},
            action_type=OPENHANDS_DISPATCH_ACTION_TYPE,
            parameters={
                key: value
                for key, value in parameters.items()
                if key
                not in {
                    "tenant_id",
                    "workspace_id",
                    "task_id",
                    "agent_id",
                    "tool_name",
                }
            },
            agent_id=agent_id,
            tool_name=tool_name,
            objective=f"Dispatch approved engineering task {task_id} to OpenHands Cloud",
            action_kernel=action_kernel,
            event_store=event_store,
            director_decision_id=decision.decision_id,
            director_approved_by=reviewer_id,
            receipt_verifier=receipt_verifier,
            idempotency_key=idempotency_key,
        )
    except Exception:
        return _blocked(OUTCOME_UNCERTAIN, missing_contract="Action Kernel execution receipt")

    kernel_result = result.get("kernel_result") if isinstance(result, Mapping) else None
    kernel_result = kernel_result if isinstance(kernel_result, Mapping) else {}
    kernel_status = str(kernel_result.get("status") or "")
    kernel_output = (
        kernel_result.get("output")
        if isinstance(kernel_result.get("output"), Mapping)
        else {}
    )
    decision_id = result.get("decision_id") if isinstance(result, Mapping) else None
    succeeded = (
        isinstance(result, Mapping)
        and result.get("status") == "succeeded"
        and result.get("ok") is True
        and result.get("receipt_verified") is True
    )
    if not succeeded:
        if kernel_status in {"approval_required", "governance_required"}:
            return _blocked(
                DIRECTOR_AUTHORIZATION_NOT_ACCEPTED,
                missing_contract="consumable Director DecisionGate decision",
                decision_id=decision_id,
                kernel_status=kernel_status,
            )
        if kernel_status == "failed":
            # A clean refusal before any provider mutation. Never retried
            # automatically, and never reported as a successful handoff.
            return _blocked(
                DISPATCH_FAILED,
                missing_contract="successful dispatch before any provider mutation",
                decision_id=decision_id,
                kernel_status=kernel_status,
                dispatch_error=str(kernel_output.get("error") or "")[:140] or None,
            )
        if kernel_status == "succeeded":
            # The kernel ran but the authoritative receipt could not be read back.
            return _blocked(
                RECEIPT_NOT_VERIFIED,
                missing_contract="authoritative execution receipt",
                decision_id=decision_id,
                kernel_status=kernel_status,
            )
        return _blocked(
            OUTCOME_UNCERTAIN,
            reconciliation_required=True,
            decision_id=decision_id,
            kernel_status=kernel_status or "unknown",
            dispatch_error=str(kernel_output.get("error") or "")[:140] or None,
        )

    # 13. Report provider evidence, never authority.
    replayed = kernel_result.get("replayed") is True
    evidence = (
        kernel_output.get("provider_evidence")
        if isinstance(kernel_output.get("provider_evidence"), Mapping)
        else {}
    )
    if evidence:
        evidence_source = "provider_response"
    elif replayed:
        # The durable execution ledger answered for this exact intent, so the
        # provider was not called again. Report only what the ledger proves.
        evidence = {
            "status": "conversation_recorded",
            "provider": "openhands_cloud",
            "task_id": task_id,
            "task_revision": task.revision,
            "plan_digest": scope.plan_digest,
            "repository_full_name": scope.repository_full_name,
            "base_revision": scope.base_revision,
            "app_conversation_id": None,
            "start_task_id": None,
            "sandbox_id": None,
            "agent_loop_started": None,
            "dispatch_authorized": False,
            "execution_authority_granted": False,
            "publish_authorized": False,
            "authoritative": False,
            "verification_status": "not_verified",
        }
        evidence_source = "durable_execution_ledger_replay"
    else:
        return _blocked(
            OUTCOME_UNCERTAIN,
            reconciliation_required=True,
            decision_id=decision_id,
            kernel_status=kernel_status,
        )
    if str(evidence.get("status") or "") != "conversation_recorded":
        return _blocked(
            OUTCOME_UNCERTAIN,
            reconciliation_required=True,
            decision_id=decision_id,
            kernel_status=kernel_status,
        )
    if (
        evidence.get("dispatch_authorized") is not False
        or evidence.get("execution_authority_granted") is not False
        or evidence.get("publish_authorized") is not False
        or evidence.get("authoritative") is not False
        or str(evidence.get("verification_status") or "") != "not_verified"
    ):
        return _blocked(
            AUTHORITY_CLAIM_REJECTED,
            missing_contract="non-authority provider projection",
            decision_id=decision_id,
        )
    return {
        "status": "replayed" if replayed else "dispatched",
        "dispatched": True,
        # A replay is answered by the durable execution ledger: no new provider
        # request was made.
        "provider_called": evidence_source == "provider_response",
        "evidence_source": evidence_source,
        # The kernel mirrors the executor's recorded provider object id under
        # "post_id"; that is the only identity a durable replay proves.
        "provider_object_id": kernel_output.get("post_id")
        or kernel_output.get("provider_object_id"),
        "authority_source": AUTHORITY_SOURCE_DIRECTOR,
        "director_approved_by": reviewer_id,
        "task_id": task_id,
        "tenant_id": tenant_id,
        "workspace_id": workspace_id,
        "task_revision": evidence.get("task_revision"),
        "task_status": task.status.value,
        "plan_digest": evidence.get("plan_digest"),
        "repository_full_name": evidence.get("repository_full_name"),
        "base_revision": evidence.get("base_revision"),
        "agent_loop_started": evidence.get("agent_loop_started"),
        "start_task_id": evidence.get("start_task_id"),
        "app_conversation_id": evidence.get("app_conversation_id"),
        "sandbox_id": evidence.get("sandbox_id"),
        "decision_id": decision_id,
        "receipt": result.get("receipt"),
        "replayed": replayed,
        "dispatch_authorized": False,
        "execution_authority_granted": False,
        "publish_authorized": False,
        "authoritative": False,
        "verification_status": "not_verified",
        "task_lifecycle_modified": False,
        "message": (
            "OpenHands conversation recorded as untrusted execution evidence. Task "
            "completion still requires KDO machine-observed test evidence and an "
            "independent review; merge, deploy and publish authority are unchanged."
        ),
    }
