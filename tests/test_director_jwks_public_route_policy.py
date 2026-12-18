from starlette.requests import Request

from middleware.request_context_middleware import _is_director_jwks_read


def _request(method: str, path: str) -> Request:
    return Request({
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [],
        "server": ("example.test", 443),
        "client": ("127.0.0.1", 12345),
    })


def test_director_jwks_get_is_public_transport():
    assert _is_director_jwks_read(_request("GET", "/director/workload/jwks"))


def test_director_jwks_rejects_non_get_transport():
    assert not _is_director_jwks_read(_request("POST", "/director/workload/jwks"))


def test_director_jwks_allowlist_is_exact():
    assert not _is_director_jwks_read(_request("GET", "/director/workload/token"))
    assert not _is_director_jwks_read(_request("GET", "/director/workload/jwks/extra"))
