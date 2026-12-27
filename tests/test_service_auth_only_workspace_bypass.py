from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_service_auth_only_endpoints_skip_tenant_binding_not_route_auth():
    middleware = (ROOT / "middleware/request_context_middleware.py").read_text()
    api = (ROOT / "api/v1.py").read_text()

    assert '"/api/v1/auth/exchange"' in middleware
    assert '"/api/v1/auth/workspace"' in middleware
    assert '"/api/v1/auth/workspace/resolve"' in middleware
    assert '"/api/v1/system/auth/validate"' in middleware
    assert "or _is_service_auth_only(path)" in middleware

    # Middleware bypasses tenant binding only. FastAPI routes retain service auth.
    assert "_service_auth: bool = Depends(require_auth)" in api
    assert "async def validate_service_credential(_service_auth: bool = Depends(require_auth))" in api
    assert "async def auth_workspace(" in api
    assert "async def auth_workspace_resolve(" in api
    assert "async def auth_exchange(" in api


def test_service_auth_only_allowlist_is_exact_and_does_not_cover_subpaths():
    middleware = (ROOT / "middleware/request_context_middleware.py").read_text()
    assert "return path in SERVICE_AUTH_ONLY_EXACT" in middleware
    assert '"/api/v1/auth/exchange/"' not in middleware
    assert '"/api/v1/auth/"' not in middleware


def test_gateway_owned_auth_never_accepts_browser_supabase_tokens():
    api = (ROOT / "api/v1.py").read_text()
    assert "email: str = Field(min_length=3, max_length=320)" in api
    assert "password: str = Field(min_length=1, max_length=1024)" in api
    assert "grant_type=password" in api
    assert '"apikey": settings.supabase_anon_key' in api
    assert "payload.access_token" not in api
    assert "gateway_password_auth" in api


def test_registered_workload_exchange_routes_bypass_human_auth_exactly():
    middleware = (ROOT / "middleware/request_context_middleware.py").read_text()

    for path in (
        '"/director/workload/nonce"',
        '"/director/workload/token"',
        '"/director/workload/resource-nonce"',
        '"/director/workload/engineering/authorize"',
        '"/director/workload/engineering/session-renewal-nonce"',
        '"/director/workload/engineering/session-renewal"',
    ):
        assert path in middleware

    # Key/session administration remains human-authenticated; no broad prefix
    # is added to PUBLIC_EXACT.
    assert '"/director/workload/keys"' not in middleware
    assert '"/director/workload/sessions/renew"' not in middleware
    assert '"/director/workload/"' not in middleware


def test_director_session_renewal_transport_bypasses_human_middleware_only_for_exact_posts():
    middleware = (ROOT / "middleware/request_context_middleware.py").read_text()

    helper_start = middleware.index("def _is_director_session_renewal_transport(")
    helper_end = middleware.index("\ndef _is_director_dpop_workload_request(", helper_start)
    helper = middleware[helper_start:helper_end]

    assert '"/director/workload/session-renewal-nonce"' in helper
    assert '"/director/workload/session-renewal"' in helper
    assert 'getattr(request, "method", "")' in helper
    assert '!= "POST"' in helper
    assert "or _is_director_session_renewal_transport(request)" in middleware

    # This is an outer middleware bypass only. The route handlers remain
    # responsible for registered-key validation and key-possession/DPoP proof.
    api = (ROOT / "services/director/workload_identity_api.py").read_text()
    assert 'async def director_session_renewal_nonce(' in api
    assert 'async def director_session_renewal(' in api
    assert "_director_renewal_thumbprint(body, request)" in api
    assert 'purpose="session_renewal"' in api

