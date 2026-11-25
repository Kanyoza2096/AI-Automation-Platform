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
        from scheduler.brand_scheduler import BrandSchedulerManager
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

        # Manual publishing must use the manager-owned scheduler so the
        # durable JobService and distributed lock dependencies are retained.
        # Constructing a one-off scheduler here would bypass that composition.
        manager = container.try_resolve(BrandSchedulerManager)
        if manager is None or not hasattr(manager, "trigger_for_brand"):
            return _err("Workspace scheduler is unavailable; manual trigger was not started", 503)

        result = await manager.trigger_for_brand(brand_id)

        response = {
            "ok": result.get("ok", False),
            "brand": result.get("brand", getattr(brand, "name", "")),
            "topic": result.get("topic", ""),
            "platforms": result.get("platforms", []),
            "duration_ms": result.get("duration_ms"),
            "job_id": result.get("job_id"),
        }
        if not result.get("ok"):
            response["error"] = result.get("error", "Unknown error")

        return _ok(response)

    except Exception as exc:
        return _safe_err(exc, "POST /api/v1/workflow/trigger")


@router.post("/workflow/post/preview")
async def preview_post(
    request: Request,
    body: dict,
    container=Depends(get_container),
    _auth=Depends(require_workspace_operator),
):
    """Generate a tenant-scoped social caption preview without publication.

    This workflow is text-only and contains no publisher, analytics, post/domain-event,
    image-rendering, job-queue, or persistent-post stage. Generic workflow
    progress telemetry remains enabled.
    """
    try:
        from repositories.brand_repository import BrandRepository
        from repositories.ai_profile_repository import AIProfileRepository

        brand_id = str(body.get("brand_id") or "").strip()
        if not brand_id:
            return _err("brand_id is required", 400)

        topic = body.get("topic")
        if topic is not None:
            if not isinstance(topic, str) or len(topic) > 500:
                return _err("topic must be a string of at most 500 characters", 400)
            topic = topic.strip() or None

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

        profile_id = str(getattr(brand, "ai_profile_id", "") or "").strip()
        if not profile_id:
            return _err("Brand AI profile is unavailable for preview", 503)
        profile_repo = await _async_wrap(container.resolve, AIProfileRepository)
        ai_profile = await _async_wrap(profile_repo.find_by_id, profile_id)
        if not ai_profile or getattr(ai_profile, "workspace_id", None) != workspace_id:
            return _err("Brand AI profile not found in the authenticated workspace", 404)

        factory = container.try_resolve("PostPreviewWorkflowFactory")
        if not callable(factory):
            return _err("Post preview workflow is unavailable", 503)
        workflow = factory(brand, ai_profile, category)

        raw_platform = (
            getattr(brand, "platform", None)
            or (getattr(brand, "metadata", None) or {}).get("primary_platform")
            or "facebook"
        )
        platform = str(getattr(raw_platform, "value", raw_platform)).strip().lower() or "facebook"
        result = await workflow.execute_async(initial_context={
            "brand": brand,
            "brand_id": brand_id,
            "workspace_id": workspace_id,
            "platform": platform,
            "source": "manual_preview",
            "topic": topic,
            "category": category,
            "preview_mode": True,
        })

        if not result.success:
            failed = result.failed_step
            return _ok({
                "preview": None,
                "status": "blocked",
                "workflow": result.workflow_name,
                "failed_step": failed.step_name if failed else None,
                "error_code": failed.error_code if failed else "post_preview_failed",
                "message": failed.error if failed else "Post preview did not complete",
                "completed_steps": [
                    step.step_name for step in result.steps if step.ok
                ],
                "publish_attempted": False,
            }, 422)

        preview = result.last_output
        if (
            not isinstance(preview, dict)
            or preview.get("mode") != "preview_only"
            or preview.get("publishable") is not False
            or preview.get("publish_attempted") is not False
        ):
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
        return _safe_err(exc, "POST /api/v1/workflow/post/preview")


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
