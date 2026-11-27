from fastapi import APIRouter, Depends, Request, HTTPException
from typing import Optional
from api.dependencies import *
from api.v1_models import *
from api.v1_helpers import *
from api.v1_stores import *

router = APIRouter()

# ═══════════════════════════════════════════════════════════════════════════
# SCHEDULE
# ═══════════════════════════════════════════════════════════════════════════

@router.get("/schedule")
async def get_schedule(
    request: Request,
    container=Depends(get_container),
    _auth: bool = Depends(require_auth),
):
    """Return scheduler status only for brands owned by the active workspace.

    BrandSchedulerManager is a process-wide scheduler registry. Its
    get_all_status() method is intentionally global for internal worker
    coordination, so this API boundary must intersect it with the
    authenticated workspace's authoritative BrandRepository records.
    Never trust a workspace id supplied by the browser for this filter.
    """
    try:
        from scheduler.brand_scheduler import BrandSchedulerManager
        from repositories.brand_repository import BrandRepository

        workspace_id = await require_workspace(request)
        brand_repo = await _async_wrap(container.resolve, BrandRepository)
        workspace_brands = await _async_wrap(
            brand_repo.find_by_workspace, workspace_id,
        )
        workspace_brand_ids = {brand.id for brand in workspace_brands}

        manager = await _async_wrap(container.resolve, BrandSchedulerManager)
        all_status = await _async_wrap(manager.get_all_status)
        scoped_status = [
            status for status in all_status
            if isinstance(status, dict)
            and status.get("brand_id") in workspace_brand_ids
        ]

        # Keep health and totals scoped to this response; manager-wide
        # aggregates could reveal activity belonging to another workspace.
        running = sum(1 for status in scoped_status if status.get("running") is True)
        return _ok({
            "schedule": scoped_status,
            "workspace_id": workspace_id,
            "totals": {
                "brands": len(scoped_status),
                "running": running,
            },
        })
    except HTTPException:
        raise
    except Exception as exc:
        return _safe_err(exc, "GET /api/v1/schedule")


@router.put("/schedule")
async def update_schedule(
    body: ScheduleUpdateRequest,
    container=Depends(get_container),
    _auth: bool = Depends(require_auth),
):
    """Update scheduler configuration.

    NOTE: MUTATION CONTRACT UNAVAILABLE — matches the frontend's own badge.
    BrandSchedulerManager exposes start/stop/trigger but not a public
    per-brand schedule mutation method. Until one exists, return 501 rather
    than pretending the update succeeded. The frontend already displays
    MUTATION CONTRACT UNAVAILABLE and disables the controls.
    """
    return _err(
        "Scheduler mutation is not implemented; the frontend already "
        "disables this control (MUTATION CONTRACT UNAVAILABLE).",
        501,
    )
