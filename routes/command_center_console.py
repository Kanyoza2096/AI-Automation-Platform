"""First-party KDO Command Center operational control surface.

The page is a credential-entry shell only. It reads and acts exclusively
through the already-authorised Director mission APIs (``/director/...``).
This module deliberately adds no data or action endpoints of its own, so the
Director's admission authority, workspace isolation and mutation checks remain
the only enforcement path.

The shell is served outside ``/api`` and ``/director``; the canonical request
context middleware therefore treats it like every other page shell. Every data
and action call the page makes is authenticated and authorised by the Director
sub-app. Without credentials the page shows an honest "unavailable" state and
no mission, agent or evidence data is fabricated.
"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse


router = APIRouter(tags=["Command Center Console"])
_TEMPLATE = Path(__file__).resolve().parents[1] / "templates" / "command_center_console.html"

_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "connect-src 'self'; "
    "img-src 'self' data:; "
    "base-uri 'none'; "
    "frame-ancestors 'none'"
)


@router.get("/command-center", response_class=HTMLResponse, include_in_schema=False)
@router.get("/command-center/missions", response_class=HTMLResponse, include_in_schema=False)
async def command_center_console_page():
    """Serve the operational control surface shell.

    No state is injected into the document. All mission, agent, evidence and
    action state is fetched from the Director mission APIs after the operator
    connects an authorised credential.
    """
    try:
        html = _TEMPLATE.read_text(encoding="utf-8")
    except OSError as exc:
        raise HTTPException(status_code=500, detail="command_center_console_unavailable") from exc
    return HTMLResponse(
        html,
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": _CSP,
        },
    )
