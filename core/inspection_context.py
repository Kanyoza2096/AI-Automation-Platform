"""Explicit, narrowly scoped inspection-request context.

Stage 1 of the KDO read-only inspection gateway. An inspection request is a
GET under ``/api/v1/inspection/workspace/``. Only those requests are allowed
to skip the organism runtime start that the canonical middleware performs for
ordinary authenticated workspace traffic.

This module does not authenticate, authorize, bind tenancy, or expose data.
Those remain in ``middleware/request_context_middleware.py`` and
``core/security/deps.py``. It only records that the request is an inspection
request so the middleware can make one explicit, auditable exception.
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Any, Optional

INSPECTION_PATH_PREFIX = "/api/v1/inspection/workspace/"
INSPECTION_STAGE = "stage1_read_only"


@dataclass(frozen=True)
class InspectionRequestContext:
    """Immutable marker for one inspection request."""

    path: str
    method: str
    workspace_id: str
    principal_id: str
    correlation_id: str
    stage: str = INSPECTION_STAGE


_inspection_ctx: ContextVar[Optional[InspectionRequestContext]] = ContextVar(
    "kanyoza_inspection_context", default=None
)


def is_inspection_request(request: Any) -> bool:
    """True only for GET requests under the dedicated inspection namespace.

    A non-GET request to the same path is *not* an inspection request. It
    therefore keeps the ordinary middleware lifecycle, and the inspection
    router will still reject it as method-not-allowed.
    """
    method = str(getattr(request, "method", "") or "").upper()
    if method != "GET":
        return False
    url = getattr(request, "url", None)
    path = str(getattr(url, "path", "") or "")
    return path.startswith(INSPECTION_PATH_PREFIX)


def set_inspection_context(ctx: InspectionRequestContext) -> Token:
    return _inspection_ctx.set(ctx)


def clear_inspection_context(token: Optional[Token] = None) -> None:
    if token is not None:
        _inspection_ctx.reset(token)
    else:
        _inspection_ctx.set(None)


def get_inspection_context() -> Optional[InspectionRequestContext]:
    return _inspection_ctx.get()
