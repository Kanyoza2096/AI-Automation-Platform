from fastapi import APIRouter, Depends, Request, HTTPException
from typing import Optional
from api.dependencies import *
from api.v1_models import *
from api.v1_helpers import *
from api.v1_stores import *

router = APIRouter()

# ═══════════════════════════════════════════════════════════════════════════
# BOT CONTROL
# ═══════════════════════════════════════════════════════════════════════════

@router.get("/bot/status")
async def bot_status(container=Depends(get_container)):
    """Get publishing status for all brands with job statistics."""
    try:
        from scheduler.brand_scheduler import BrandSchedulerManager
        from config.settings import settings
        
        manager = await _async_wrap(container.resolve, BrandSchedulerManager)
        all_status = await _async_wrap(manager.get_all_status)
        
        # Try to get aggregate job stats
        job_stats = {}
        try:
            from services.job_service import JobService
            job_service = await _async_wrap(container.try_resolve, "JobService")
            if job_service:
                job_stats = await _async_wrap(job_service.get_today_stats)
        except Exception:
            pass
        
        return _ok({
            "brands": all_status,
            "brands_active": len(all_status),
            "services": {
                "gemini": bool(settings.gemini_key),
                "facebook": settings.is_configured,
                "guardian": settings.guardian_configured,
                "supabase": settings.supabase_enabled,
            },
            "today_stats": job_stats,
            "as_of": datetime.now(timezone.utc).isoformat(),
        })
    except Exception as exc:
        return _safe_err(exc, "GET /api/v1/bot/status")


@router.post("/bot/post")
async def force_post(
    request: Request,
    body: dict = {},
    container=Depends(get_container),
    _auth=Depends(require_workspace_operator),
):
    """Force a post now for a brand owned by the authenticated workspace.
    
    Returns job_id for traceability (Architecture §29).
    """
    try:
        from repositories.brand_repository import BrandRepository
        from repositories.ai_profile_repository import AIProfileRepository
        
        brand_id = body.get("brand_id", "") if body else ""
        workspace_id = str(getattr(_auth, "workspace_id", "") or "").strip()

        if not workspace_id:
            return _err("Authenticated workspace context is required", 403)
        if not brand_id:
            return _err("brand_id is required", 400)

        brand_repo = await _async_wrap(container.resolve, BrandRepository)
        brand = await _async_wrap(brand_repo.find_by_id, brand_id)

        # Do not allow a workspace operator to trigger another tenant's brand.
        if not brand or str(getattr(brand, "workspace_id", "") or "") != workspace_id:
            return _err("Brand not found in the authenticated workspace", 404)
        
        ai_profile = None
        if getattr(brand, 'ai_profile_id', None):
            ai_repo = await _async_wrap(container.resolve, AIProfileRepository)
            ai_profile = await _async_wrap(ai_repo.find_by_id, brand.ai_profile_id)
        
        if not ai_profile:
            return _err(f"No AI profile for brand '{brand_id}'", 400)
        profile_workspace_id = getattr(ai_profile, "workspace_id", None)
        if profile_workspace_id and str(profile_workspace_id) != workspace_id:
            return _err("Brand AI profile is not owned by the authenticated workspace", 404)

        from scheduler.brand_scheduler import BrandSchedulerManager, _brand_publish_platform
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
                entry_point="api.bot.post",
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
            from services.director.manual_content_intake import (
                ManualContentIntakeError,
                submit_manual_content_mission,
            )
            objective = body.get("objective") if isinstance(body, dict) else None
            if objective is not None and (
                not isinstance(objective, str)
                or not objective.strip()
                or len(objective) > 4000
            ):
                return _err("objective must be a non-empty string of at most 4000 characters", 400)
            platform = body.get("platform") if isinstance(body, dict) else None
            if platform is None:
                platform = _brand_publish_platform(brand)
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
            try:
                intake = await submit_manual_content_mission(
                    container=container,
                    workspace_id=workspace_id,
                    brand_id=brand_id,
                    platform=platform,
                    objective=objective,
                    idempotency_key=idempotency_key,
                )
            except ManualContentIntakeError as exc:
                return _err(str(exc), exc.status_code)
            return _ok(intake, 202 if intake.get("ok") else 503)

        # Routine manual posts use the same durable BrandScheduler job path
        # as scheduled content. No Swarm/Colony mission is required.
        manager = await _async_wrap(container.resolve, BrandSchedulerManager)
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
            "brand_id": brand_id,
            "brand": result.get("brand", brand.name),
            "queued": result.get("queued", False),
            "published": result.get("published", False),
            "topic": result.get("topic", ""),
            "platforms": result.get("platforms", []),
            "duration_ms": result.get("duration_ms"),
            "job_id": result.get("job_id"),
            "status": result.get("status", "QUEUED"),
            "publishing_route": "brand_scheduler",
        }, status_code=202)
    except Exception as exc:
        return _safe_err(exc, "POST /api/v1/bot/post")


@router.post("/bot/news")
async def force_news(
    body: dict = {},
    _auth: bool = Depends(require_auth),
):
    """Explicit safe hold for legacy news publication.

    Scheduled news has no workspace-scoped Director mission contract yet, so
    this route fails closed with an observable reason instead of invoking a
    legacy direct publisher.
    """
    try:
        from services.content_routing import hold_decision, record_content_route_decision

        category = body.get("category") if isinstance(body, dict) else None
        decision = hold_decision(
            reason_code="scheduled_news_safe_hold",
            detail=(
                "Scheduled news requires a governed news capability and "
                "workspace-scoped Director mission; legacy direct news "
                "publication remains fenced."
            ),
            entry_point="api.bot.news",
            phase="intake",
        )
        record_content_route_decision(decision)
        return _ok({
            "queued": False,
            "status": "held",
            "reason_code": decision.reason_code,
            "category": category,
            "director_routed": False,
            "external_actions_authorized": False,
        }, 409)
    except Exception as exc:
        return _safe_err(exc, "POST /api/v1/bot/news")


@router.post("/bot/engage")
async def force_engage(_auth: bool = Depends(require_workspace_operator)):
    """Force engagement run."""
    try:
        from services.social_monitor import social_monitor
        queued = await _async_wrap(social_monitor.run_engagement)
        return _ok({"queued": bool(queued)}, 202)
    except Exception as exc:
        return _safe_err(exc, "POST /api/v1/bot/engage")

