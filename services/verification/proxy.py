"""HTTPS-origin-preserving proxy from KDO's public app to loopback verifier."""
from __future__ import annotations

import httpx
from fastapi import FastAPI, Request
from starlette.responses import Response

VERIFIER_LOOPBACK_ORIGIN = "http://127.0.0.1:10001"
FORWARDED_HEADERS = frozenset({
    "authorization", "dpop", "content-type", "idempotency-key",
})


def register_verification_proxy(app: FastAPI) -> None:
    @app.api_route(
        "/internal/verification/{path:path}",
        methods=["GET", "POST"],
        include_in_schema=False,
    )
    async def verification_proxy(path: str, request: Request) -> Response:
        if request.scope.get("query_string"):
            return Response(
                content='{"detail":"Query parameters are not accepted"}',
                status_code=400,
                media_type="application/json",
            )
        headers = {
            key: value for key, value in request.headers.items()
            if key.lower() in FORWARDED_HEADERS
        }
        raw_path = request.scope.get("raw_path")
        if not isinstance(raw_path, bytes) or not raw_path.startswith(b"/internal/verification/"):
            return Response(
                content='{"detail":"Verification path is invalid"}',
                status_code=400,
                media_type="application/json",
            )
        try:
            encoded_path = raw_path.decode("ascii")
        except UnicodeDecodeError:
            return Response(
                content='{"detail":"Verification path is invalid"}',
                status_code=400,
                media_type="application/json",
            )
        target = f"{VERIFIER_LOOPBACK_ORIGIN}{encoded_path}"
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(connect=1.5, read=30.0, write=10.0, pool=2.0),
                follow_redirects=False,
                trust_env=False,
            ) as client:
                upstream = await client.request(
                    request.method,
                    target,
                    headers=headers,
                    content=await request.body(),
                )
        except httpx.HTTPError:
            return Response(
                content='{"detail":"Independent verification is unavailable"}',
                status_code=503,
                media_type="application/json",
                headers={"Retry-After": "5"},
            )

        content_type = upstream.headers.get("content-type", "application/json")
        return Response(
            content=upstream.content,
            status_code=upstream.status_code,
            media_type=content_type.split(";", 1)[0],
        )


__all__ = ["register_verification_proxy"]
