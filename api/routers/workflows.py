from fastapi import APIRouter, Depends, Request, HTTPException
from typing import Optional
from api.dependencies import *
from api.v1_models import *
from api.v1_helpers import *
from api.v1_stores import *
from workflows import AVAILABLE_WORKFLOWS

router = APIRouter()


def _filter_workflow_history_for_workspace(entries, workspace_id: str):
    """Return only records explicitly owned by the authenticated workspace."""
    if not workspace_id:
        return []
    return [entry for entry in entries or [] if entry.get("workspace_id") == workspace_id]


# ═══════════════════════════════════════════════════════════════════════════
# WORKFLOWS
# ═══════════════════════════════════════════════════════════════════════════

@router.get("/workflow")
async def list_workflows(
    request: Request,
    workflow_history: AsyncWorkflowHistory = Depends(get_workflow_history),
    _auth: bool = Depends(require_auth),
):
    """List available workflows with last run info for the active workspace."""
    workspace_id = await require_workspace(request)
    history = _filter_workflow_history_for_workspace(
        await workflow_history.get_all(), workspace_id,
    )
    last_runs = {}
    for entry in reversed(history):
        name = entry.get("workflow")
        if name and name not in last_runs:
            last_runs[name] = entry

    workflows = [
        {"name": n, **{k: v for k, v in m.items() if k != "class"}, "last_run": last_runs.get(n)}
        for n, m in AVAILABLE_WORKFLOWS.items()
    ]
    return _ok({"workflows": workflows})


@router.post("/workflow/run")
async def run_workflow(
    body: WorkflowRunRequest,
    _auth=Depends(require_workspace_operator),
):
    """Legacy all-brands workflow execution is disabled.

    The old implementation ignored the requested workflow name and triggered
    every registered brand. Use the governed single-brand command instead.
    """
    return _err(
        "Global workflow execution is disabled; use the governed brand-specific trigger.",
        410,
    )


@router.get("/workflow/status")
async def workflow_status(
    request: Request,
    container=Depends(get_container),
    _auth: bool = Depends(require_auth),
):
    try:
        from scheduler.brand_scheduler import BrandSchedulerManager
        from repositories.brand_repository import BrandRepository
        workspace_id = await require_workspace(request)
        brand_repo = await _async_wrap(container.resolve, BrandRepository)
        workspace_brands = await _async_wrap(brand_repo.find_by_workspace, workspace_id)
        brand_ids = {brand.id for brand in workspace_brands}
        manager = await _async_wrap(container.resolve, BrandSchedulerManager)
        all_status = await _async_wrap(manager.get_all_status)
        all_status = [status for status in all_status if status.get("brand_id") in brand_ids]
        running = sum(1 for s in all_status if s.get("running"))
        return _ok({
            "status": "running" if running > 0 else "idle",
            "brands": all_status,
            "brands_running": running,
        })
    except Exception as exc:
        return _safe_err(exc, "GET /api/v1/workflow/status")


@router.get("/workflow/history")
async def workflow_history_endpoint(
    request: Request,
    workflow_history: AsyncWorkflowHistory = Depends(get_workflow_history),
    _auth: bool = Depends(require_auth),
    limit: int = 20,
):
    """Get workflow run history — workspace-scoped."""
    try:
        limit = min(50, max(1, limit))
        workspace_id = await require_workspace(request)
        entries = _filter_workflow_history_for_workspace(
            await workflow_history.get_recent(limit), workspace_id,
        )

        return _ok({
            "history": entries,
            "count": len(entries),
            "workspace_id": workspace_id,
        })
    except Exception as exc:
        return _safe_err(exc, "GET /api/v1/workflow/history")


@router.get("/workflow/publishing-evidence")
async def workflow_publishing_evidence(
    request: Request,
    container=Depends(get_container),
    _auth: bool = Depends(require_auth),
    limit: int = 100,
):
    """Read durable scheduler jobs and Facebook receipts for the signed workspace.

    This endpoint is deliberately observational. It does not pause, resume,
    trigger, retry, generate or publish content.
    """
    try:
        from services.job_service import JobService
        from services.publishing_evidence import build_publishing_evidence_payload

        bounded_limit = min(200, max(1, int(limit)))
        workspace_id = await require_workspace(request)
        if not workspace_id:
            raise HTTPException(status_code=403, detail="Authenticated workspace is required")

        job_service = await _async_wrap(container.resolve, JobService)
        jobs = await job_service.find_by_workspace(workspace_id, limit=bounded_limit)
        client = job_service._require_client()
        source_errors: dict[str, str] = {}

        async def read_workspace_rows(
            table_name: str,
            columns: str,
            timestamp_column: str,
        ) -> list[dict]:
            try:
                query = (
                    client.table(table_name)
                    .select(columns)
                    .eq("workspace_id", workspace_id)
                    .order(timestamp_column, desc=True)
                    .limit(bounded_limit)
                )
                result = await _async_wrap(lambda: query.execute())
                return [dict(row) for row in (result.data or [])]
            except Exception as exc:
                logger.warning(
                    "Director publishing evidence source unavailable table=%s workspace=%s error=%s",
                    table_name,
                    workspace_id,
                    type(exc).__name__,
                )
                source_errors[table_name] = "read_failed"
                return []

        post_history = await read_workspace_rows(
            "post_history",
            "id,brand_id,workspace_id,facebook_post_id,published_at,created_at,decision_id,degraded,media_status,intelligence_mode",
            "published_at",
        )
        deliveries = await read_workspace_rows(
            "content_social_deliveries",
            "candidate_id,brand_id,workspace_id,platform,status,decision_id,authority_granted,external_side_effect_executed,execution_id,provider_object_id,action_status,created_at,updated_at",
            "updated_at",
        )
        engagement = await read_workspace_rows(
            "social_engagement_observations",
            "observation_id,workspace_id,platform,provider_post_id,likes,comments,shares,impressions,reach,clicks,engagement_rate,measured_at,source,verified",
            "measured_at",
        )
        post_records = await read_workspace_rows(
            "posts",
            "id,workspace_id,brand_id,platform,post_id,platform_post_id,published_at,engagement_count,likes,comments,shares,updated_at",
            "updated_at",
        )
        campaign_outcomes = await read_workspace_rows(
            "social_campaign_outcomes",
            "outcome_record_id,workspace_id,outcome_state,business_success,attribution_basis,explicit_campaign_attribution,confidence,updated_at",
            "updated_at",
        )

        payload = build_publishing_evidence_payload(
            workspace_id=workspace_id,
            jobs=jobs,
            post_history=post_history,
            deliveries=deliveries,
            engagement_observations=engagement,
            post_records=post_records,
            campaign_outcomes=campaign_outcomes,
            source_errors=source_errors,
        )
        payload["query_limit"] = bounded_limit
        return _ok(payload)
    except Exception as exc:
        return _safe_err(exc, "GET /api/v1/workflow/publishing-evidence")


@router.post("/workflow/pause")
async def workflow_pause(_auth=Depends(require_workspace_operator)):
    """Global scheduler pause is disabled until workspace-scoped pause exists."""
    return _err(
        "Global scheduler pause is disabled until workspace-scoped pause/resume is available.",
        410,
    )


@router.post("/workflow/trigger")
async def workflow_trigger(
    request: Request,
    body: dict = {},
    container=Depends(get_container),
    _auth=Depends(require_workspace_operator),
):
    """Trigger a workflow run for a specific brand."""
    try:
        from repositories.brand_repository import BrandRepository

        brand_id = body.get("brand_id", "") if body else ""

        if not brand_id:
            return _err("brand_id is required. Pass {'brand_id': 'your-brand-id'}", 400)

        brand_repo = await _async_wrap(container.resolve, BrandRepository)
        brand = await _async_wrap(brand_repo.find_by_id, brand_id)

        if not brand:
            return _err(f"Brand '{brand_id}' not found", 404)

        # The operator role alone is not sufficient: bind the target brand to
        # the authenticated workspace before resolving profiles or scheduling.
        workspace_id = await require_workspace(request)
        if getattr(brand, "workspace_id", None) != workspace_id:
            return _err("Brand not found in the authenticated workspace", 404)

        # Every active brand in this workspace uses the same durable manual
        # Director intake. It enters the same mission, KB, swarm, evidence, and
        # governed Action Kernel/outbox path as a scheduled slot; the trigger
        # itself grants no publish authority.
        from services.content_routing import (
            content_publishing_enabled,
            content_publishing_route,
            director_content_routing_enabled,
            evaluate_brand_content_eligibility,
            record_content_route_decision,
        )
        route = content_publishing_route()
        if not content_publishing_enabled() or route == "invalid":
            return _err(
                "Content publishing is disabled or its selected route is invalid; no publishing job was created",
                409,
            )
        if route == "director":
            route_decision = evaluate_brand_content_eligibility(
                brand,
                workspace_id=workspace_id,
                entry_point="api.workflow.trigger",
                phase="intake",
            )
            record_content_route_decision(route_decision)
            if not director_content_routing_enabled():
                return _err("Director content routing is disabled", 409)
            if not route_decision.eligible:
                return _err(
                    "Brand is not eligible for Director content routing "
                    f"({route_decision.reason_code})",
                    409,
                )
            from uuid import uuid4
            from services.director import get_director
            from services.director.scheduled_mission_requests import (
                build_manual_mission_request,
                derive_manual_request_nonce,
            )
            objective = body.get("objective") if isinstance(body, dict) else None
            if objective is not None and (not isinstance(objective, str) or not objective.strip() or len(objective) > 4000):
                return _err("objective must be a non-empty string of at most 4000 characters", 400)
            platform = body.get("platform", "facebook") if isinstance(body, dict) else "facebook"
            if not isinstance(platform, str) or not platform.strip() or len(platform) > 40:
                return _err("platform must be a non-empty string of at most 40 characters", 400)
            idempotency_key = (
                request.headers.get("Idempotency-Key")
                or (body.get("idempotency_key") if isinstance(body, dict) else None)
            )
            if idempotency_key is not None:
                if not isinstance(idempotency_key, str) or len(idempotency_key) > 256:
                    return _err(
                        "Idempotency-Key must be a string of at most 256 characters", 400
                    )
                idempotency_key = idempotency_key.strip() or None

            director = await get_director()
            director_store = getattr(director, "store", None) if director else None
            supabase = getattr(director_store, "supabase", None) if director_store else None
            if supabase is None:
                return _err("Director intake is unavailable; no publishing job was created", 503)

            request_nonce = (
                derive_manual_request_nonce(workspace_id, idempotency_key) or str(uuid4())
            )
            request_envelope = build_manual_mission_request(
                workspace_id=workspace_id,
                brand_id=brand_id,
                platform=platform,
                objective=objective or (
                    "Create a fresh, evidence-grounded Facebook post for this brand. "
                    "Use the approved brand voice and audience context."
                ),
                expected_outcome=(
                    "A complete brand-appropriate post grounded only in the brand "
                    "Knowledge Base. If and only if the Director mission completes "
                    "all evidence, brand-policy, publication, and Action Kernel "
                    "checks, hand it to the existing governed publishing pipeline. "
                    "The trigger itself grants no execution or publishing authority."
                ),
                request_nonce=request_nonce,
                publication_intent=True,
            )
            receipt_response = await _async_wrap(
                lambda: supabase.rpc(
                    "record_director_manual_mission_request",
                    {"p_request": request_envelope},
                ).execute()
            )
            receipt = getattr(receipt_response, "data", None)
            if isinstance(receipt, list):
                receipt = receipt[0] if receipt else None
            if isinstance(receipt, str):
                import json
                try:
                    receipt = json.loads(receipt)
                except (TypeError, ValueError):
                    receipt = None
            if not isinstance(receipt, dict) or receipt.get("received") is not True:
                return _err("Director could not durably accept this request; no publishing job was created", 503)

            # Enqueue immediately after the durable inbox receipt. Proposal generation
            # can take longer than the gateway's request deadline, so it belongs to
            # the existing event consumer, not this synchronous HTTP request.
            try:
                from core.unified_bus import UnifiedEventBus
                event_bus = container.try_resolve(UnifiedEventBus)
                event_id = None
                if event_bus is not None:
                    event_id = await event_bus.publish_event(
                        "director.scheduled_content_mission.requested",
                        request_envelope,
                        source="api.manual_director_intake",
                    )
            except Exception:
                event_id = None

            if not event_id:
                return _ok({
                    "ok": False,
                    "status": "received_dispatch_unavailable",
                    "request_id": request_envelope["request_id"],
                    "correlation_id": request_envelope["correlation_id"],
                    "director_intake": True,
                    "publishing_job_created": False,
                    "mission_admitted": False,
                    "agents_spawned": False,
                    "external_actions_authorized": False,
                    "error": "Request is durable, but Director event dispatch was not accepted.",
                }, status_code=503)

            return _ok({
                "ok": True,
                "status": "queued_for_processing",
                "brand": getattr(brand, "name", ""),
                "request_id": request_envelope["request_id"],
                "correlation_id": request_envelope["correlation_id"],
                "event_id": str(event_id),
                "replayed": bool(receipt.get("replayed")),
                "director_intake": True,
                "publishing_job_created": False,
                "mission_admitted": False,
                "agents_spawned": False,
                "external_actions_authorized": False,
            }, status_code=202)
        # Routine posts use the established BrandScheduler workflow by default.
        # The manager owns the durable JobService, tenant scheduler and Redis locks.
        from scheduler.brand_scheduler import BrandSchedulerManager

        manager = container.try_resolve(BrandSchedulerManager)
        if manager is None or not hasattr(manager, "trigger_for_brand"):
            return _err("Workspace scheduler is unavailable; manual trigger was not started", 503)
        manager.set_container(container)
        idempotency_key = (
            request.headers.get("Idempotency-Key")
            or (body.get("idempotency_key") if isinstance(body, dict) else None)
        )
        if idempotency_key is not None:
            if not isinstance(idempotency_key, str) or len(idempotency_key) > 256:
                return _err("Idempotency-Key must be a string of at most 256 characters", 400)
            idempotency_key = idempotency_key.strip() or None
        result = await manager.trigger_for_brand(brand_id, idempotency_key=idempotency_key)
        if not result.get("ok"):
            return _err(
                result.get("error", "Manual publish job could not be durably queued"),
                503,
            )
        return _ok({
            "ok": True,
            "status": result.get("status", "QUEUED"),
            "brand_id": brand_id,
            "brand": result.get("brand", getattr(brand, "name", "")),
            "queued": result.get("queued", False),
            "published": result.get("published", False),
            "job_id": result.get("job_id"),
            "director_intake": False,
            "publishing_route": "brand_scheduler",
        }, status_code=202)

    except Exception as exc:
        return _safe_err(exc, "POST /api/v1/workflow/trigger")


@router.post("/workflow/article/preview")
async def preview_article(
    request: Request,
    body: dict,
    container=Depends(get_container),
    _auth=Depends(require_workspace_operator),
):
    """Generate and review one brand article without entering the publish path.

    The target brand is resolved only after authenticating the caller's
    workspace. The dry-run workflow has no PublishArticleStep, and this
    endpoint never invokes the scheduler or governed publish executor.
    """
    try:
        from repositories.brand_repository import BrandRepository
        from repositories.knowledge_repository import KnowledgeRepository
        from workflows.article_workflow import ArticlePublishWorkflow

        brand_id = str(body.get("brand_id") or "").strip()
        if not brand_id:
            return _err("brand_id is required", 400)

        category = body.get("category")
        if category is not None:
            if not isinstance(category, str) or len(category) > 100:
                return _err("category must be a string of at most 100 characters", 400)
            category = category.strip() or None

        workspace_id = await require_workspace(request)
        brand_repo = await _async_wrap(container.resolve, BrandRepository)
        brand = await _async_wrap(brand_repo.find_by_id, brand_id)
        if not brand or getattr(brand, "workspace_id", None) != workspace_id:
            return _err("Brand not found in the authenticated workspace", 404)

        knowledge_repo = await _async_wrap(container.resolve, KnowledgeRepository)
        workflow = ArticlePublishWorkflow(
            brand=brand,
            knowledge_repo=knowledge_repo,
            category=category,
            dry_run=True,
        )
        result = await workflow.execute_async(initial_context={
            "brand": brand,
            "brand_id": brand_id,
            "workspace_id": workspace_id,
            "platform": "website",
            "source": "manual_preview",
        })

        if not result.success:
            failed = result.failed_step
            return _ok({
                "preview": None,
                "status": "blocked",
                "workflow": result.workflow_name,
                "failed_step": failed.step_name if failed else None,
                "error_code": failed.error_code if failed else "article_preview_failed",
                "message": failed.error if failed else "Article preview did not complete",
                "review_diagnostics": (
                    (failed.error_detail or {}).get("review_diagnostics")
                    if failed and isinstance(failed.error_detail, dict) else None
                ),
                "completed_steps": [
                    step.step_name for step in result.steps if step.ok
                ],
                "publish_attempted": False,
            }, 422)

        preview = result.last_output
        if not isinstance(preview, dict) or preview.get("publishable") is not False:
            return _err("Preview workflow returned an invalid non-publishing artifact", 500)

        return _ok({
            "status": "preview_ready",
            "workflow": result.workflow_name,
            "duration_ms": round(result.total_ms),
            "preview": preview,
            "publish_attempted": False,
        })
    except HTTPException:
        raise
    except Exception as exc:
        return _safe_err(exc, "POST /api/v1/workflow/article/preview")


@router.post("/workflow/jobs/{job_id}/cancel")
async def cancel_pending_workflow_job(
    job_id: str,
    request: Request,
    container=Depends(get_container),
    _auth=Depends(require_workspace_operator),
):
    """Cancel a pending durable job owned by the authenticated workspace."""
    try:
        from services.job_service import JobService
        from repositories.brand_repository import BrandRepository

        workspace_id = await require_workspace(request)
        job_service = await _async_wrap(container.resolve, JobService)
        job = await _async_wrap(job_service.find_by_id, job_id)
        if not job or getattr(job, "workspace_id", None) != workspace_id:
            return _err("Job not found in the authenticated workspace", 404)

        brand_repo = await _async_wrap(container.resolve, BrandRepository)
        brand = await _async_wrap(brand_repo.find_by_id, job.brand_id)
        if not brand or getattr(brand, "workspace_id", None) != workspace_id:
            return _err("Job brand not found in the authenticated workspace", 404)

        cancelled = await _async_wrap(
            job_service.cancel_pending_job, job_id, workspace_id,
        )
        if cancelled is None:
            return _err(
                "Job is no longer pending; it may already be running or terminal.",
                409,
            )
        return _ok({
            "job_id": cancelled.job_id,
            "brand_id": cancelled.brand_id,
            "workspace_id": workspace_id,
            "status": cancelled.status.value,
            "cancelled_at": cancelled.completed_at.isoformat() if cancelled.completed_at else None,
        })
    except Exception as exc:
        return _safe_err(exc, "POST /api/v1/workflow/jobs/{job_id}/cancel")


@router.post("/workflow/{workflow_id}/cancel")
async def cancel_workflow(
    workflow_id: str,
    _auth=Depends(require_workspace_operator),
):
    """History-only cancellation is disabled; it did not cancel durable work."""
    return _err(
        "Workflow cancellation is unavailable until a durable workspace-scoped cancellation contract exists.",
        410,
    )


@router.post("/workflow/{workflow_id}/rollback")
async def rollback_workflow(
    workflow_id: str,
    _auth=Depends(require_workspace_operator),
):
    """History-only rollback is disabled; it did not reverse executed work."""
    return _err(
        "Workflow rollback is unavailable until a durable workspace-scoped rollback contract exists.",
        410,
    )
