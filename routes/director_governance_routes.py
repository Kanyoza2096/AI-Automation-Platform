"""Director governance HTTP surface — read-only.

Exposes the lenses the Director can consult and the counters for the decisions
it has formed. Nothing here decides, executes or grants authority; it only
reports the governance plane that replaced the retired governance.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends

from core.security.deps import require_auth_context

logger = logging.getLogger("kanyoza.routes.director_governance")

router = APIRouter(
    prefix="/api/v1/director/governance",
    tags=["director-governance"],
    dependencies=[Depends(require_auth_context)],
)


@router.get("/status")
async def governance_status():
    try:
        from services.director.deliberation import get_director_governance

        return {"ok": True, **get_director_governance().get_status()}
    except Exception as exc:
        logger.debug("governance status unavailable: %s", exc)
        return {
            "ok": False,
            "status": "unavailable",
            "authority": "director",
            "execution_authority_granted": False,
        }


@router.get("/lenses")
async def governance_lenses():
    try:
        from services.director.deliberation.lenses import DEFAULT_LENSES

        return {
            "ok": True,
            "lenses": [
                {
                    "name": lens.name,
                    "capability": lens.capability,
                    "applies_to": sorted(level.value for level in lens.applies_to),
                    "veto_at": sorted(level.value for level in lens.veto_at),
                }
                for lens in DEFAULT_LENSES
            ],
        }
    except Exception as exc:
        logger.debug("governance lenses unavailable: %s", exc)
        return {"ok": False, "lenses": []}
