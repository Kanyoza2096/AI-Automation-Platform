"""Authenticated KDO AI Software Engineering console.

The UI is real; execution data and decisions are delegated to an explicitly
configured host provider on ``app.state.kdo_engineering_console_provider``.
This router deliberately does not fabricate tasks, agent activity, or approvals.
Without the host provider it returns 503 rather than falling back to demo state.
"""
from __future__ import annotations

import inspect
import json
import hashlib
import hmac
import os
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from starlette.concurrency import run_in_threadpool

from api.dependencies import (
    auth_user_email_var,
    auth_workspace_id_var,
    create_rate_limit_dependency,
    require_auth,
    require_workspace_operator,
)

router = APIRouter(tags=["KDO Engineering Console"])
_TEMPLATE = Path(__file__).resolve().parents[1] / "templates" / "kdo_engineering_console.html"


async def _call(value: Any, *args: Any, **kwargs: Any) -> Any:
    # Provider methods are commonly synchronous (Postgres repositories and the
    # structured LLM gateway). Calling them directly from an async route blocks
    # the event loop for the full database/model latency, starving unrelated
    # health, task, and realtime HTTP requests. Execute the call in Starlette's
    # context-preserving worker pool; if it returns an awaitable, await it here.
    result = await run_in_threadpool(value, *args, **kwargs)
    return await result if inspect.isawaitable(result) else result


def _verified_gateway_context(request: Request) -> dict[str, str] | None:
    """Verify the KCPG-signed actor/workspace envelope when supplied.

    The Python service credential authenticates the gateway-to-core channel; this
    separate HMAC binds the end-user actor and authorized workspace to that call.
    Unsigned/partial context is rejected rather than trusted from arbitrary headers.
    """
    header_names = {
        "timestamp": "x-kcpg-context-timestamp",
        "request_id": "x-kcpg-context-request-id",
        "workspace_id": "x-kcpg-context-workspace-id",
        "actor_id": "x-kcpg-context-actor-id",
        "actor_role": "x-kcpg-context-actor-role",
        "platform_role": "x-kcpg-context-platform-role",
        "signature": "x-kcpg-context-signature",
    }
    values = {key: request.headers.get(header) for key, header in header_names.items()}
    required_keys = ("timestamp", "request_id", "workspace_id", "actor_id", "actor_role", "signature")
    present = [values[key] is not None for key in required_keys]
    if not any(present):
        return None
    if not all(present):
        raise HTTPException(status_code=403, detail="incomplete_kcpg_context")
    secret = os.getenv("KCPG_CONTEXT_SIGNING_SECRET", "").strip()
    if len(secret) < 32:
        raise HTTPException(status_code=503, detail="kcpg_context_signing_not_configured")
    try:
        timestamp = int(values["timestamp"])
    except (TypeError, ValueError):
        raise HTTPException(status_code=403, detail="invalid_kcpg_context_timestamp")
    if abs(int(time.time() * 1000) - timestamp) > 300_000:
        raise HTTPException(status_code=403, detail="expired_kcpg_context")
    # Current KCPG gateways sign an explicit platform-role claim, including an
    # empty value. Preserve verification of older five-field envelopes only
    # when the optional header is genuinely absent.
    canonical_parts = (values["timestamp"], values["request_id"], values["workspace_id"], values["actor_id"], values["actor_role"])
    canonical = "|".join(canonical_parts + (values["platform_role"],)) if values["platform_role"] is not None else "|".join(canonical_parts)
    expected = hmac.new(secret.encode(), canonical.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, values["signature"]):
        raise HTTPException(status_code=403, detail="invalid_kcpg_context_signature")
    if not values["workspace_id"].strip() or not values["actor_id"].strip() or not values["request_id"].strip():
        raise HTTPException(status_code=403, detail="invalid_kcpg_context_identity")
    return values


def _workspace_id(request: Request) -> str:
    gateway_context = _verified_gateway_context(request)
    workspace_id = gateway_context["workspace_id"] if gateway_context else auth_workspace_id_var.get()
    if not workspace_id:
        ctx = getattr(request.state, "request_context", None)
        workspace_id = getattr(ctx, "workspace_id", None) if ctx else None
    if not isinstance(workspace_id, str) or not workspace_id.strip():
        raise HTTPException(status_code=403, detail="authenticated_workspace_required")
    return workspace_id


def _actor_id(request: Request) -> str:
    gateway_context = _verified_gateway_context(request)
    if gateway_context:
        return gateway_context["actor_id"]
    return auth_user_email_var.get() or "authenticated_user"


def _provider(request: Request) -> Any:
    provider = getattr(request.app.state, "kdo_engineering_console_provider", None)
    if provider is None:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "engineering_runtime_not_connected",
                "message": "The engineering console UI is available, but the production task/event provider has not been wired into this application instance.",
            },
        )
    return provider


def _require_method(provider: Any, method_name: str):
    method = getattr(provider, method_name, None)
    if not callable(method):
        raise HTTPException(status_code=503, detail=f"engineering_provider_missing_{method_name}")
    return method


def _raise_provider_error(exc: Exception) -> None:
    """Translate expected persistence/workflow failures without leaking internals."""
    from services.kdo_engineering_task_repository import EngineeringTaskConflict, EngineeringTaskNotFound, EngineeringTaskScopeError
    from services.kdo_engineering_phase16_5 import Phase165Error
    from services.kdo_engineering_postgres_repositories import PostgresEngineeringRepositoryError
    from services.kdo_engineering_phase16_2 import Phase162Error
    from services.kdo_engineering_phase16_3 import Phase163Error
    from services.kdo_engineering_governed_actions import GovernedEngineeringActionError
    from services.kdo_engineering_console_admission import EngineeringBuildAdmissionConfigurationError
    from services.kdo_engineering_console_provider import EngineeringConsoleProviderError
    from services.kdo_engineering_task_messages import (
        EngineeringFollowUpInvalid,
        EngineeringFollowUpRejected,
    )
    if isinstance(exc, EngineeringFollowUpInvalid):
        raise HTTPException(status_code=422, detail=exc.reason) from exc
    if isinstance(exc, EngineeringFollowUpRejected):
        # A follow-up never approves, executes, or silently drops. Refusals are
        # typed so the client can distinguish a state conflict from a transient error.
        raise HTTPException(
            status_code=429 if exc.reason == "engineering_follow_up_limit_reached" else 409,
            detail={
                "error": "engineering_follow_up_rejected",
                "reason": exc.reason,
                "retryable": False,
            },
        ) from exc
    if isinstance(exc, (Phase162Error, Phase163Error)) and str(exc).startswith("unauthorized_"):
        raise HTTPException(status_code=403, detail="engineering_build_admission_scope_rejected") from exc
    if isinstance(exc, GovernedEngineeringActionError):
        raise HTTPException(status_code=503, detail="governed_build_admission_outcome_unconfirmed") from exc
    if isinstance(exc, EngineeringBuildAdmissionConfigurationError):
        raise HTTPException(status_code=503, detail="governed_build_admission_unavailable") from exc
    if isinstance(exc, (EngineeringTaskConflict, Phase162Error, Phase163Error)):
        raise HTTPException(status_code=409, detail="engineering_task_revision_or_workflow_conflict") from exc
    if isinstance(exc, EngineeringTaskNotFound):
        raise HTTPException(status_code=404, detail="engineering_task_not_found") from exc
    if isinstance(exc, EngineeringTaskScopeError):
        raise HTTPException(status_code=403, detail="engineering_task_scope_rejected") from exc
    if isinstance(exc, EngineeringConsoleProviderError):
        reason = str(exc)
        if reason.startswith("dynamic_planning_failed:"):
            diagnostic = reason.split(":", 1)[1]
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "engineering_plan_generation_failed",
                    "reason": diagnostic,
                    "message": "The task and repository pin are saved, but AI plan generation failed. You can retry plan generation without creating another task.",
                },
            ) from exc
        raise HTTPException(status_code=503, detail="engineering_persistence_or_provider_unavailable") from exc
    if isinstance(exc, (Phase165Error, PostgresEngineeringRepositoryError)):
        raise HTTPException(status_code=503, detail="engineering_persistence_or_provider_unavailable") from exc
    raise exc


@router.get("/engineering/console", response_class=HTMLResponse, include_in_schema=False)
async def engineering_console_page():
    """Serve the first-party engineering cockpit; API state is never mocked."""
    try:
        html = _TEMPLATE.read_text(encoding="utf-8")
    except OSError as exc:
        raise HTTPException(status_code=500, detail="engineering_console_template_unavailable") from exc
    return HTMLResponse(html, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@router.get("/api/v1/engineering/console/capabilities")
async def engineering_console_capabilities(
    request: Request, _auth: bool = Depends(require_auth),
):
    workspace_id = _workspace_id(request)
    provider = _provider(request)
    result = await _call(_require_method(provider, "capabilities"), workspace_id=workspace_id)
    if not isinstance(result, dict):
        raise HTTPException(status_code=502, detail="invalid_engineering_provider_response")
    # The provider reports actual runtime wiring, not UI assumptions.
    return result


@router.get("/api/v1/engineering/console/tasks")
async def engineering_console_tasks(
    request: Request, limit: int = Query(30, ge=1, le=100), _auth: bool = Depends(require_auth),
):
    workspace_id = _workspace_id(request)
    provider = _provider(request)
    try:
        result = await _call(_require_method(provider, "list_tasks"), workspace_id=workspace_id, limit=limit)
    except Exception as exc:
        _raise_provider_error(exc)
    if not isinstance(result, dict) or not isinstance(result.get("tasks"), list):
        raise HTTPException(status_code=502, detail="invalid_engineering_provider_response")
    return result


@router.post("/api/v1/engineering/console/tasks", status_code=202)
async def engineering_console_submit_task(
    request: Request, body: dict = Body(...), _auth: bool = Depends(require_auth),
):
    workspace_id = _workspace_id(request)
    objective = body.get("objective")
    criteria = body.get("acceptance_criteria", [])
    if not isinstance(objective, str) or not objective.strip() or len(objective) > 12000:
        raise HTTPException(status_code=422, detail="objective_required_max_12000_characters")
    if not isinstance(criteria, list) or len(criteria) > 30 or any(not isinstance(x, str) or not x.strip() or len(x) > 1000 for x in criteria):
        raise HTTPException(status_code=422, detail="acceptance_criteria_must_be_a_list_of_at_most_30_nonempty_strings")
    provider = _provider(request)
    try:
        result = await _call(
            _require_method(provider, "submit_task"),
            workspace_id=workspace_id,
            user_id=_actor_id(request),
            objective=objective.strip(),
            acceptance_criteria=[x.strip() for x in criteria],
            idempotency_key=body.get("idempotency_key"),
        )
    except Exception as exc:
        _raise_provider_error(exc)
    if not isinstance(result, dict) or not result.get("task_id"):
        raise HTTPException(status_code=502, detail="invalid_engineering_provider_response")
    return result


@router.post("/api/v1/engineering/console/tasks/{task_id}/messages", status_code=202)
async def engineering_console_append_follow_up(
    task_id: str,
    request: Request,
    body: dict = Body(...),
    _auth: Any = Depends(require_workspace_operator),
    _rate: Any = create_rate_limit_dependency(
        "engineering_console_follow_up", max_per_minute=30
    ),
):
    """Record an operator follow-up on an existing task.

    The message is durably persisted and audited. This endpoint never approves a
    plan, starts a build, writes code, merges, deploys, or grants privileges. A
    follow-up reaches a task agent/planner only when a real consumer is wired;
    otherwise the response truthfully reports ``recorded_pending_consumer``.
    """
    workspace_id = _workspace_id(request)
    actor_id = _actor_id(request)
    if not actor_id or actor_id == "authenticated_user":
        raise HTTPException(status_code=403, detail="authenticated_operator_identity_required")
    if not isinstance(task_id, str) or not task_id.strip() or len(task_id) > 256:
        raise HTTPException(status_code=422, detail="invalid_engineering_task_id")
    message = body.get("message")
    if not isinstance(message, str) or "\x00" in message:
        raise HTTPException(status_code=422, detail="message_required_max_4000_characters")
    message = message.strip()
    if not message or len(message) > 4000:
        raise HTTPException(status_code=422, detail="message_required_max_4000_characters")
    idempotency_key = body.get("idempotency_key")
    if idempotency_key is not None:
        if not isinstance(idempotency_key, str):
            raise HTTPException(status_code=422, detail="idempotency_key_must_be_a_string")
        if len(idempotency_key.strip()) > 200:
            raise HTTPException(status_code=422, detail="idempotency_key_exceeds_max_length")
    provider = _provider(request)
    try:
        result = await _call(
            _require_method(provider, "append_follow_up"),
            task_id=task_id.strip(),
            workspace_id=workspace_id,
            user_id=actor_id,
            message=message,
            idempotency_key=idempotency_key,
        )
    except Exception as exc:
        _raise_provider_error(exc)
    if (
        not isinstance(result, dict)
        or result.get("task_id") != task_id.strip()
        or result.get("workspace_id") != workspace_id
        or result.get("status") not in {"accepted", "queued"}
        or not isinstance(result.get("message_id"), str)
        or not result["message_id"].strip()
        or not isinstance(result.get("correlation_id"), str)
        or not result["correlation_id"].strip()
        or result.get("approval_triggered") is not False
        or result.get("execution_started") is not False
    ):
        raise HTTPException(status_code=502, detail="invalid_engineering_follow_up_response")
    return result


@router.get("/api/v1/engineering/console/repositories")
async def engineering_console_repositories(
    request: Request,
    per_page: int = Query(50, ge=1, le=100),
    page: int = Query(1, ge=1),
    _auth: bool = Depends(require_workspace_operator),
):
    """List repositories visible to the workspace-bound GitHub connection."""
    workspace_id = _workspace_id(request)
    provider = _provider(request)
    try:
        result = await _call(
            _require_method(provider, "list_repositories"),
            workspace_id=workspace_id,
            per_page=per_page,
            page=page,
        )
    except Exception as exc:
        _raise_provider_error(exc)
    if not isinstance(result, dict) or not isinstance(result.get("repositories"), list):
        raise HTTPException(status_code=502, detail="invalid_github_repository_inventory")
    return result


@router.post("/api/v1/engineering/console/repositories", status_code=201)
async def engineering_console_create_repository(
    request: Request,
    response: Response,
    body: dict = Body(...),
    _auth: bool = Depends(require_workspace_operator),
):
    """Create a private-by-default repository through an explicitly enabled connector."""
    workspace_id = _workspace_id(request)
    actor_id = _actor_id(request)
    name = body.get("name")
    owner_type = body.get("owner_type", "user")
    owner = body.get("owner")
    private = body.get("private", True)
    description = body.get("description", "")
    confirm = body.get("confirm")
    decision_id = body.get("decision_id")
    if not isinstance(name, str) or not name.strip() or len(name) > 100:
        raise HTTPException(status_code=422, detail="repository_name_required_max_100_characters")
    if owner_type not in {"user", "organization"}:
        raise HTTPException(status_code=422, detail="repository_owner_type_invalid")
    if owner is not None and not isinstance(owner, str):
        raise HTTPException(status_code=422, detail="repository_owner_invalid")
    if owner_type == "organization" and (
        not isinstance(owner, str) or not owner.strip() or len(owner) > 100
    ):
        raise HTTPException(status_code=422, detail="organization_owner_required")
    if owner_type == "user" and owner is not None:
        raise HTTPException(status_code=422, detail="personal_repository_owner_is_authenticated_user")
    if not isinstance(private, bool):
        raise HTTPException(status_code=422, detail="repository_private_must_be_boolean")
    if not isinstance(description, str) or len(description) > 350:
        raise HTTPException(status_code=422, detail="repository_description_invalid")
    if confirm is not True:
        raise HTTPException(status_code=422, detail="explicit_repository_creation_confirmation_required")
    if not isinstance(decision_id, str) or not decision_id.strip() or len(decision_id) > 256:
        raise HTTPException(status_code=422, detail="approved_github_repository_create_decision_required")
    provider = _provider(request)
    try:
        result = await _call(
            _require_method(provider, "create_repository"),
            workspace_id=workspace_id,
            user_id=actor_id,
            name=name.strip(),
            owner_type=owner_type,
            owner=owner,
            private=private,
            description=description,
            confirm=True,
            decision_id=decision_id.strip(),
        )
    except Exception as exc:
        _raise_provider_error(exc)
    if isinstance(result, dict) and result.get("status") in {"governance_required", "approval_required"}:
        raise HTTPException(status_code=403, detail="approved_github_repository_create_decision_required")
    if not isinstance(result, dict) or result.get("status") not in {"succeeded", "uncertain"}:
        raise HTTPException(status_code=502, detail="invalid_github_repository_creation_result")
    if result.get("status") == "uncertain":
        response.status_code = 202
    return result


@router.post("/api/v1/engineering/console/tasks/{task_id}/repository")
async def engineering_console_bind_repository(
    task_id: str,
    request: Request,
    body: dict = Body(...),
    _auth: bool = Depends(require_workspace_operator),
):
    """Bind a verified repository + immutable base commit before plan submission."""
    workspace_id = _workspace_id(request)
    actor_id = _actor_id(request)
    repository_full_name = body.get("repository_full_name")
    base_ref = body.get("base_ref")
    expected_revision = body.get("expected_revision")
    if not isinstance(task_id, str) or not task_id.strip() or len(task_id) > 256:
        raise HTTPException(status_code=422, detail="invalid_engineering_task_id")
    if not isinstance(repository_full_name, str) or len(repository_full_name) > 201:
        raise HTTPException(status_code=422, detail="repository_full_name_required")
    if base_ref is not None and (
        not isinstance(base_ref, str) or not base_ref.strip() or len(base_ref) > 255
    ):
        raise HTTPException(status_code=422, detail="repository_base_ref_invalid")
    if (
        isinstance(expected_revision, bool)
        or not isinstance(expected_revision, int)
        or expected_revision < 1
    ):
        raise HTTPException(status_code=422, detail="expected_revision_required")
    provider = _provider(request)
    try:
        result = await _call(
            _require_method(provider, "bind_repository"),
            task_id=task_id,
            workspace_id=workspace_id,
            user_id=actor_id,
            repository_full_name=repository_full_name,
            base_ref=base_ref,
            expected_revision=expected_revision,
        )
    except Exception as exc:
        _raise_provider_error(exc)
    if not isinstance(result, dict) or result.get("task_id") != task_id:
        raise HTTPException(status_code=502, detail="invalid_repository_binding_result")
    return result


@router.post("/api/v1/engineering/console/tasks/{task_id}/workspace/reconcile")
async def engineering_console_reconcile_workspace(
    task_id: str,
    request: Request,
    _auth: bool = Depends(require_workspace_operator),
):
    """Restore a task's persisted workspace for review; never resumes a build."""
    workspace_id = _workspace_id(request)
    actor_id = _actor_id(request)
    if not actor_id or actor_id == "authenticated_user":
        raise HTTPException(status_code=403, detail="authenticated_operator_identity_required")
    if not isinstance(task_id, str) or not task_id.strip() or len(task_id) > 256:
        raise HTTPException(status_code=422, detail="invalid_engineering_task_id")
    provider = _provider(request)
    try:
        result = await _call(
            _require_method(provider, "reconcile_workspace"),
            task_id=task_id,
            workspace_id=workspace_id,
            user_id=actor_id,
        )
    except Exception as exc:
        _raise_provider_error(exc)
    if (
        not isinstance(result, dict)
        or result.get("task_id") != task_id
        or result.get("automatic_resume") is not False
        or result.get("release_authorized") not in {False, None}
    ):
        raise HTTPException(status_code=502, detail="invalid_workspace_recovery_response")
    return result


@router.get("/api/v1/engineering/console/tasks/{task_id}")
async def engineering_console_task_detail(
    task_id: str, request: Request, _auth: bool = Depends(require_auth),
):
    workspace_id = _workspace_id(request)
    provider = _provider(request)
    try:
        result = await _call(_require_method(provider, "get_task"), task_id=task_id, workspace_id=workspace_id)
    except Exception as exc:
        _raise_provider_error(exc)
    if not isinstance(result, dict):
        raise HTTPException(status_code=404, detail="engineering_task_not_found")
    return result


@router.get("/api/v1/engineering/console/tasks/{task_id}/events")
async def engineering_console_task_events(
    task_id: str, request: Request,
    after_sequence: int = Query(0, ge=0), limit: int = Query(200, ge=1, le=500),
    _auth: bool = Depends(require_auth),
):
    workspace_id = _workspace_id(request)
    provider = _provider(request)
    try:
        result = await _call(
            _require_method(provider, "list_events"), task_id=task_id,
            workspace_id=workspace_id, after_sequence=after_sequence, limit=limit,
        )
    except Exception as exc:
        _raise_provider_error(exc)
    if not isinstance(result, dict) or not isinstance(result.get("events"), list):
        raise HTTPException(status_code=502, detail="invalid_engineering_provider_response")
    return result


@router.post("/api/v1/engineering/console/tasks/{task_id}/plan/generate")
async def engineering_console_generate_plan(
    task_id: str, request: Request, _auth: bool = Depends(require_auth),
):
    """Generate an AI plan proposal; never executes or approves the plan."""
    workspace_id = _workspace_id(request)
    provider = _provider(request)
    try:
        result = await _call(_require_method(provider, "generate_plan"),
                             task_id=task_id, workspace_id=workspace_id)
    except Exception as exc:
        _raise_provider_error(exc)
    if not isinstance(result, dict) or not isinstance(result.get("steps"), list):
        raise HTTPException(status_code=502, detail="invalid_engineering_planner_response")
    return result


@router.post("/api/v1/engineering/console/tasks/{task_id}/plan")
async def engineering_console_submit_plan(
    task_id: str, request: Request, body: dict = Body(...),
    _auth: bool = Depends(require_workspace_operator),
):
    """Persist a proposed plan before an independent operator reviews it.

    This endpoint records a plan supplied by an upstream planner/operator. It does
    not itself invoke an LLM or claim dynamic agent planning is wired.
    """
    workspace_id = _workspace_id(request)
    steps = body.get("steps")
    if not isinstance(steps, list) or not 1 <= len(steps) <= 30 or any(
        not isinstance(step, str) or not step.strip() or len(step) > 2000 for step in steps
    ):
        raise HTTPException(status_code=422, detail="steps_must_be_1_to_30_nonempty_strings_max_2000_characters")
    assignments = body.get("assignments")
    if assignments is not None and (
        not isinstance(assignments, list) or not 3 <= len(assignments) <= 12
        or any(not isinstance(item, dict) for item in assignments)
    ):
        raise HTTPException(status_code=422, detail="assignments_must_be_3_to_12_objects")
    summary = body.get("summary")
    if summary is not None and (not isinstance(summary, str) or len(summary) > 4000):
        raise HTTPException(status_code=422, detail="invalid_plan_summary")
    planner = body.get("planner")
    if planner is not None and not isinstance(planner, dict):
        raise HTTPException(status_code=422, detail="invalid_planner_evidence")
    provider = _provider(request)
    try:
        result = await _call(
            _require_method(provider, "submit_plan"), task_id=task_id,
            workspace_id=workspace_id, user_id=_actor_id(request),
            steps=[step.strip() for step in steps], assignments=assignments,
            summary=summary, planner=planner,
        )
    except Exception as exc:
        _raise_provider_error(exc)
    if not isinstance(result, dict) or not result.get("task_id"):
        raise HTTPException(status_code=502, detail="invalid_engineering_provider_response")
    return result


@router.post("/api/v1/engineering/console/tasks/{task_id}/decision")
async def engineering_console_task_decision(
    task_id: str, request: Request, body: dict = Body(...),
    _auth: bool = Depends(require_workspace_operator),
):
    workspace_id = _workspace_id(request)
    decision = body.get("decision")
    expected_revision = body.get("expected_revision")
    if decision not in {"approve", "reject"}:
        raise HTTPException(status_code=422, detail="decision_must_be_approve_or_reject")
    if not isinstance(expected_revision, int) or isinstance(expected_revision, bool) or expected_revision < 1:
        raise HTTPException(status_code=422, detail="expected_revision_required")
    provider = _provider(request)
    try:
        result = await _call(
            _require_method(provider, "decide"), task_id=task_id, workspace_id=workspace_id,
            user_id=_actor_id(request),
            decision=decision, expected_revision=expected_revision,
        )
    except Exception as exc:
        _raise_provider_error(exc)
    if not isinstance(result, dict):
        raise HTTPException(status_code=502, detail="invalid_engineering_provider_response")
    return result



@router.post("/api/v1/engineering/console/tasks/{task_id}/build/admit", status_code=202)
async def engineering_console_admit_build(
    task_id: str,
    request: Request,
    _auth: bool = Depends(require_workspace_operator),
):
    """Request separate Council-governed admission of an already approved plan.

    This endpoint never executes the build. The provider must be explicitly
    enabled by KDO_ENGINEERING_BUILD_ADMISSION_ENABLED, and the durable Action
    Kernel contract must return a canonical receipt before the job becomes
    claimable. The authenticated workspace is the only scope accepted here.
    """
    workspace_id = _workspace_id(request)
    actor_id = _actor_id(request)
    if not actor_id or actor_id == "authenticated_user":
        raise HTTPException(status_code=403, detail="authenticated_operator_identity_required")
    if not task_id.strip() or len(task_id) > 256:
        raise HTTPException(status_code=422, detail="invalid_engineering_task_id")

    provider = _provider(request)
    try:
        result = await _call(
            _require_method(provider, "admit_build"),
            task_id=task_id,
            workspace_id=workspace_id,
            user_id=actor_id,
        )
    except Exception as exc:
        _raise_provider_error(exc)

    if (
        not isinstance(result, dict)
        or result.get("status") != "admitted"
        or result.get("task_id") != task_id
        or result.get("workspace_id") != workspace_id
        or result.get("admission_receipt_verified") is not True
        or result.get("execution_started") is not False
        or not isinstance(result.get("job_id"), str)
        or not result["job_id"].strip()
    ):
        raise HTTPException(status_code=502, detail="invalid_governed_build_admission_response")
    return result


def _openhands_service(request: Request) -> Any | None:
    """Return the optional OpenHands dispatch facade, or ``None`` when disabled."""
    provider = getattr(request.app.state, "kdo_engineering_console_provider", None)
    return getattr(provider, "openhands", None)


def _raise_openhands_error(exc: Exception) -> None:
    """Translate OpenHands dispatch refusals without leaking provider internals."""
    from services.kdo_engineering_openhands_dispatch import OpenHandsDispatchError

    if not isinstance(exc, OpenHandsDispatchError):
        _raise_provider_error(exc)
        return
    if exc.category == "unauthorized":
        raise HTTPException(
            status_code=403,
            detail={"error": "openhands_dispatch_not_authorized", "reason": exc.reason},
        ) from exc
    if exc.category == "not_found":
        raise HTTPException(
            status_code=404,
            detail={"error": "openhands_conversation_not_found", "reason": exc.reason},
        ) from exc
    if exc.category == "conflict":
        raise HTTPException(
            status_code=409,
            detail={"error": "openhands_dispatch_rejected", "reason": exc.reason},
        ) from exc
    if exc.reconciliation_required:
        detail: dict[str, Any] = {
            "error": "openhands_dispatch_reconciliation_required",
            "reason": exc.reason,
            "ambiguous": exc.ambiguous,
            "reconciliation_required": True,
        }
        pending = exc.pending_link
        if callable(getattr(pending, "as_evidence", None)):
            detail["link"] = pending.as_evidence()
        raise HTTPException(status_code=503, detail=detail) from exc
    raise HTTPException(
        status_code=503,
        detail={"error": "openhands_provider_unavailable", "reason": exc.reason},
    ) from exc


@router.get("/api/v1/engineering/console/openhands/readiness")
async def engineering_console_openhands_readiness(
    request: Request, _auth: bool = Depends(require_workspace_operator),
):
    """Report OpenHands Cloud readiness without mutating provider state.

    Read-only: the probe performs at most one documented GET and never creates a
    conversation. It is deliberately not part of the global health gate, so a
    disabled or unavailable provider cannot change platform readiness.
    """
    workspace_id = _workspace_id(request)
    service = _openhands_service(request)
    if service is None:
        return {
            "provider": "openhands_cloud",
            "status": "disabled",
            "reason_code": "openhands_cloud_provider_disabled",
            "enabled": False,
            "credential_configured": False,
            "checked": False,
            "mutating": False,
            "dispatch_available": False,
            "workspace_id": workspace_id,
        }
    try:
        result = await _call(service.readiness, workspace_id=workspace_id)
    except Exception as exc:
        _raise_openhands_error(exc)
    if not isinstance(result, dict) or result.get("mutating") is not False:
        raise HTTPException(status_code=502, detail="invalid_openhands_readiness_response")
    return result


@router.post(
    "/api/v1/engineering/console/tasks/{task_id}/openhands/dispatch", status_code=202,
)
async def engineering_console_openhands_dispatch(
    task_id: str,
    request: Request,
    body: dict | None = Body(default=None),
    _auth: bool = Depends(require_workspace_operator),
):
    """Dispatch an already approved, repository-bound task to OpenHands Cloud.

    The only caller-controlled input is ``autorun``. Repository, branch, plan,
    tenant, workspace and actor identity all come from the persisted task and the
    authenticated request; no URL, repository, branch or plan is accepted here.
    The provider conversation is untrusted execution evidence and the task
    lifecycle is never modified by this route.
    """
    workspace_id = _workspace_id(request)
    actor_id = _actor_id(request)
    if not actor_id or actor_id == "authenticated_user":
        raise HTTPException(status_code=403, detail="authenticated_operator_identity_required")
    if not isinstance(task_id, str) or not task_id.strip() or len(task_id) > 256:
        raise HTTPException(status_code=422, detail="invalid_engineering_task_id")
    payload = {} if body is None else body
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="request_body_must_be_object")
    autorun = payload.get("autorun", True)
    if not isinstance(autorun, bool):
        raise HTTPException(status_code=422, detail="autorun_must_be_boolean")

    service = _openhands_service(request)
    if service is None:
        # Disabled means inert: no client, no store, no network, no dispatch.
        raise HTTPException(
            status_code=503,
            detail={
                "error": "openhands_cloud_provider_disabled",
                "reason": "openhands_cloud_provider_disabled",
            },
        )
    try:
        result = await _call(
            service.dispatch,
            task_id=task_id,
            tenant_id=workspace_id,
            workspace_id=workspace_id,
            actor_id=actor_id,
            autorun=autorun,
        )
    except Exception as exc:
        _raise_openhands_error(exc)
    if (
        not isinstance(result, dict)
        or result.get("task_id") != task_id
        or not isinstance(result.get("link"), dict)
        or result.get("dispatch_authorized") is not False
        or result.get("execution_authority_granted") is not False
        or result.get("publish_authorized") is not False
        or result.get("task_lifecycle_modified") is not False
    ):
        raise HTTPException(status_code=502, detail="invalid_openhands_dispatch_response")
    return result


@router.get("/api/v1/engineering/console/tasks/{task_id}/openhands")
async def engineering_console_openhands_task_status(
    task_id: str, request: Request, _auth: bool = Depends(require_auth),
):
    """Read the recorded provider conversation state; never authoritative."""
    workspace_id = _workspace_id(request)
    if not isinstance(task_id, str) or not task_id.strip() or len(task_id) > 256:
        raise HTTPException(status_code=422, detail="invalid_engineering_task_id")
    service = _openhands_service(request)
    if service is None:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "openhands_cloud_provider_disabled",
                "reason": "openhands_cloud_provider_disabled",
            },
        )
    try:
        result = await _call(
            service.status,
            task_id=task_id,
            tenant_id=workspace_id,
            workspace_id=workspace_id,
        )
    except Exception as exc:
        _raise_openhands_error(exc)
    if (
        not isinstance(result, dict)
        or result.get("task_id") != task_id
        or not isinstance(result.get("link"), dict)
        or result.get("authoritative") is not False
        or result.get("task_lifecycle_modified") is not False
        or result.get("provider_completion_is_not_kdo_completion") is not True
    ):
        raise HTTPException(status_code=502, detail="invalid_openhands_status_response")
    return result
