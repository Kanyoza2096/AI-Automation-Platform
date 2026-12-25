"""HTTP transport for the read-only Director MCP bridge.

Mounted on the Director app as ``POST /mcp`` (externally ``/director/mcp``).
The route is a thin transport wrapper: the adapter in ``mcp_readonly`` is the
authentication and authorization boundary. The feature flag is checked here so
a disabled bridge is indistinguishable from a route that does not exist.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Callable

from fastapi import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

logger = logging.getLogger("kdo.director.mcp_routes")


def _parse_error() -> JSONResponse:
    return JSONResponse(
        status_code=400,
        content={
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32700, "message": "parse_error"},
        },
    )


def _too_large() -> JSONResponse:
    return JSONResponse(
        status_code=413,
        content={
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "request_too_large"},
        },
    )


async def _read_bounded_body(request: Request, limit: int) -> tuple[bytes | None, Response | None]:
    """Read the request body with a hard byte cap, independent of Content-Length.

    A declared Content-Length over the limit is rejected before reading. The
    streamed byte count is authoritative afterwards, so a chunked request (no
    Content-Length) or a request that lies about its length cannot exceed
    ``limit``.
    """
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > limit:
                return None, _too_large()
        except ValueError:
            return None, _parse_error()

    chunks: list[bytes] = []
    total = 0
    try:
        async for chunk in request.stream():
            if not chunk:
                continue
            total += len(chunk)
            if total > limit:
                return None, _too_large()
            chunks.append(chunk)
    except Exception:
        # A disconnect or a body that cannot be read is a client-side error.
        return None, _parse_error()
    return b"".join(chunks), None


def register_director_mcp_routes(
    app: Any,
    *,
    director: Any,
    get_runtime: Callable[[], Any],
) -> None:
    from .mcp_readonly import (
        MAX_REQUEST_BYTES,
        DirectorMcpAdapter,
        build_director_mcp_adapter,
        director_mcp_enabled,
    )

    @app.post("/mcp")
    async def director_mcp(request: Request) -> Response:
        if not director_mcp_enabled():
            raise HTTPException(status_code=404, detail="Director MCP bridge is disabled")

        body, error = await _read_bounded_body(request, MAX_REQUEST_BYTES)
        if error is not None:
            return error

        try:
            payload = json.loads(body.decode("utf-8"))
        except Exception:
            return _parse_error()

        adapter = getattr(app.state, "director_mcp_adapter", None)
        if not isinstance(adapter, DirectorMcpAdapter):
            adapter = build_director_mcp_adapter(get_runtime=get_runtime, director=director)
            app.state.director_mcp_adapter = adapter

        response = await adapter.handle(payload, dict(request.headers))
        if response is None:
            return Response(status_code=202)
        return JSONResponse(status_code=200, content=response)


__all__ = ["register_director_mcp_routes"]
