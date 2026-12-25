"""HTTP transport for the read-only Director MCP bridge.

Mounted on the Director app as ``POST /mcp`` (externally ``/director/mcp``).
The route is a thin transport wrapper: the adapter in ``mcp_readonly`` is the
authentication and authorization boundary. The feature flag is checked here so
a disabled bridge is indistinguishable from a route that does not exist.
"""
from __future__ import annotations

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

        declared_length = request.headers.get("content-length")
        if declared_length is not None:
            try:
                too_large = int(declared_length) > MAX_REQUEST_BYTES
            except ValueError:
                return _parse_error()
            if too_large:
                return JSONResponse(
                    status_code=413,
                    content={
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": "request_too_large"},
                    },
                )

        try:
            payload = await request.json()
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
