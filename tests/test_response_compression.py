"""Tests for response compression in `main._configure_response_compression`.

Compression is applied to a bare FastAPI app so the tests exercise the exact
middleware configuration `create_app` installs, without booting the platform.
"""

import json

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.testclient import TestClient

from middleware.response_compression import configure_response_compression

LARGE = {"rows": [{"id": index, "topic": "devotional " * 20} for index in range(50)]}


def _app():
    app = FastAPI()

    @app.get("/large")
    async def large():
        return JSONResponse(LARGE)

    @app.get("/small")
    async def small():
        return JSONResponse({"status": "ready"})

    @app.get("/stream")
    async def stream():
        async def gen():
            yield b"data: one\n\n"
            yield b"data: two\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream")

    configure_response_compression(app)
    return app


def _client(app, **kwargs):
    return TestClient(app, **kwargs)


def test_large_json_response_is_compressed_and_round_trips():
    client = _client(_app())
    # TestClient sends Accept-Encoding: gzip by default, so the baseline has to
    # ask for an identity encoding explicitly.
    plain = client.get("/large", headers={"Accept-Encoding": "identity"})
    compressed = client.get("/large", headers={"Accept-Encoding": "gzip"})

    assert plain.status_code == compressed.status_code == 200
    assert "content-encoding" not in plain.headers
    assert compressed.headers["content-encoding"] == "gzip"
    assert "accept-encoding" in compressed.headers["vary"].lower()
    # httpx decodes the body, so both must decode to the same JSON.
    assert compressed.json() == LARGE == plain.json()
    wire_plain = int(plain.headers["content-length"])
    wire_gzip = int(compressed.headers["content-length"])
    assert wire_gzip < wire_plain


def test_small_response_stays_uncompressed():
    client = _client(_app())
    response = client.get("/small", headers={"Accept-Encoding": "gzip"})

    assert response.status_code == 200
    assert "content-encoding" not in response.headers
    assert response.json() == {"status": "ready"}


def test_event_stream_is_never_compressed():
    client = _client(_app())
    with client.stream("GET", "/stream", headers={"Accept-Encoding": "gzip"}) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        assert "content-encoding" not in response.headers
        body = b"".join(response.iter_bytes())
    assert body == b"data: one\n\ndata: two\n\n"


def test_operator_kill_switch_disables_compression(monkeypatch):
    monkeypatch.setenv("KDO_RESPONSE_GZIP_ENABLED", "false")
    app = FastAPI()

    @app.get("/large")
    async def large():
        return JSONResponse(LARGE)

    assert configure_response_compression(app) is False
    response = _client(app).get("/large", headers={"Accept-Encoding": "gzip"})
    assert "content-encoding" not in response.headers


def test_minimum_size_is_configurable(monkeypatch):
    monkeypatch.setenv("KDO_RESPONSE_GZIP_MIN_BYTES", "10")
    app = FastAPI()

    @app.get("/small")
    async def small():
        return JSONResponse({"status": "ready"})

    assert configure_response_compression(app) is True
    response = _client(app).get("/small", headers={"Accept-Encoding": "gzip"})
    assert response.headers["content-encoding"] == "gzip"
    assert response.json() == {"status": "ready"}


def test_invalid_minimum_size_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("KDO_RESPONSE_GZIP_MIN_BYTES", "not-a-number")
    app = FastAPI()
    assert configure_response_compression(app) is True


def test_wire_size_matches_an_explicit_gzip_of_the_body():
    import gzip

    client = _client(_app())
    compressed = client.get("/large", headers={"Accept-Encoding": "gzip"})
    expected = len(gzip.compress(json.dumps(LARGE, separators=(",", ":")).encode("utf-8"), 6))
    # Same order of magnitude as compressing the payload ourselves: the point is
    # that the declared content-length really is compressed bytes.
    assert int(compressed.headers["content-length"]) <= expected * 1.5


def test_compression_normalises_declared_encoding(monkeypatch):
    """A handler that already compressed must not be compressed twice."""
    import gzip

    payload = gzip.compress(json.dumps(LARGE).encode("utf-8"))
    app = FastAPI()

    @app.get("/precompressed")
    async def precompressed():
        from starlette.responses import Response

        return Response(
            content=payload,
            media_type="application/json",
            headers={"Content-Encoding": "gzip"},
        )

    configure_response_compression(app)
    response = _client(app).get("/precompressed", headers={"Accept-Encoding": "gzip"})
    assert response.headers["content-encoding"] == "gzip"
    # Recompressing would change the length; the handler's bytes pass through.
    assert int(response.headers["content-length"]) == len(payload)
    assert response.json() == LARGE


def test_small_response_stays_identity_when_an_outer_middleware_rechunks():
    """Compression must sit directly above the router.

    Several platform middlewares re-send the body they receive. If gzip sits
    above them it only sees a chunked stream, has no length to compare against
    ``minimum_size``, and gzips a 113-byte health payload into a slightly larger
    one. Installed first (innermost), the body still carries its length and the
    small response passes through untouched.
    """
    app = FastAPI()
    configure_response_compression(app)

    @app.middleware("http")
    async def rechunk(request, call_next):
        response = await call_next(request)
        body = b"".join([chunk async for chunk in response.body_iterator])

        async def gen():
            yield body

        from starlette.responses import StreamingResponse

        return StreamingResponse(gen(), media_type="application/json")

    @app.get("/small")
    async def small():
        return JSONResponse({"status": "ready"})

    response = _client(app).get("/small", headers={"Accept-Encoding": "gzip"})
    assert response.status_code == 200
    # The body the caller receives is the uncompressed JSON, not a gzip blob
    # that is larger than the payload it wraps.
    assert "content-encoding" not in response.headers
    assert response.json() == {"status": "ready"}
