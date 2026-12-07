import json

import httpx
import pytest

from services.connectors.github_adapter import GitHubAdapter
from services.connectors.enterprise_provider_base import ProviderAdapterError


def adapter(handler, *, allow_mutations=False, allow_high_risk=False):
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return GitHubAdapter(
        token="test-secret-token",
        client=client,
        allow_mutations=allow_mutations,
        allow_high_risk=allow_high_risk,
    )


def test_resolve_commit_returns_exact_sha_and_quotes_ref():
    sha = "a" * 40
    requests = []

    def handler(request):
        requests.append(request)
        assert request.headers["authorization"] == "Bearer test-secret-token"
        return httpx.Response(200, json={"sha": sha})

    github = adapter(handler)
    try:
        result = github.resolve_commit("Owner", "Repository", "feature/one")
    finally:
        github.close()

    assert result == {
        "repository": "Owner/Repository",
        "requested_ref": "feature/one",
        "commit_sha": sha,
    }
    assert requests[0].url.raw_path.endswith(b"/commits/feature%2Fone")


def test_resolve_commit_rejects_untrusted_or_non_sha_response():
    github = adapter(lambda request: httpx.Response(200, json={"sha": "not-a-sha"}))
    try:
        with pytest.raises(ProviderAdapterError, match="SHA"):
            github.resolve_commit("owner", "repo", "main")
        with pytest.raises(ValueError, match="repository_ref_invalid"):
            github.resolve_commit("owner", "repo", "../main")
    finally:
        github.close()


def test_archive_download_uses_auth_only_for_api_redirect_not_codeload():
    archive = b"bounded-archive-payload"
    calls = []

    def handler(request):
        calls.append(request)
        if request.url.host == "api.github.com":
            assert request.headers["authorization"] == "Bearer test-secret-token"
            return httpx.Response(
                302,
                headers={
                    "location": "https://codeload.github.com/owner/repo/legacy.tar.gz/" + "a" * 40 + "?token=signed"
                },
            )
        assert request.url.host == "codeload.github.com"
        assert "authorization" not in request.headers
        return httpx.Response(200, content=archive, headers={"content-length": str(len(archive))})

    github = adapter(handler)
    try:
        result = github.download_repository_archive("owner", "repo", "a" * 40)
    finally:
        github.close()

    assert result == archive
    assert len(calls) == 2


def test_archive_download_rejects_untrusted_redirect_host():
    def handler(request):
        return httpx.Response(
            302,
            headers={"location": "https://attacker.example/owner/repo/archive.tar.gz"},
        )

    github = adapter(handler)
    try:
        with pytest.raises(ProviderAdapterError, match="redirect host or path rejected"):
            github.download_repository_archive("owner", "repo", "a" * 40)
    finally:
        github.close()


def test_archive_download_enforces_size_limit_during_stream():
    def handler(request):
        if request.url.host == "api.github.com":
            return httpx.Response(
                302,
                headers={"location": "https://codeload.github.com/owner/repo/legacy.tar.gz/" + "a" * 40},
            )
        return httpx.Response(200, content=b"123456", headers={"content-length": "6"})

    github = adapter(handler)
    try:
        with pytest.raises(ProviderAdapterError, match="exceeded size limit"):
            github.download_repository_archive("owner", "repo", "a" * 40, max_bytes=5)
    finally:
        github.close()


def test_create_repository_requires_both_mutation_capability_and_explicit_confirmation():
    calls = []

    def handler(request):
        calls.append(request)
        assert request.method == "POST"
        assert request.url.path == "/orgs/example-org/repos"
        assert request.headers["authorization"] == "Bearer test-secret-token"
        payload = json.loads(request.content)
        assert payload["name"] == "new-project"
        assert payload["private"] is True
        return httpx.Response(201, json={
            "id": 123,
            "full_name": "example-org/new-project",
            "html_url": "https://github.com/example-org/new-project",
            "private": True,
            "default_branch": "main",
        })

    github = adapter(handler, allow_mutations=True, allow_high_risk=True)
    try:
        with pytest.raises(PermissionError, match="confirm=True"):
            github.create_repository(
                "new-project", owner="example-org", owner_type="organization",
            )
        result = github.create_repository(
            "new-project", owner="example-org", owner_type="organization",
            private=True, confirm=True,
        )
    finally:
        github.close()

    assert len(calls) == 1
    assert result["status"] == "succeeded"
    assert result["metadata"]["repository"] == "example-org/new-project"
    assert result["metadata"]["private"] is True


def test_personal_repository_creation_uses_authenticated_user_endpoint():
    def handler(request):
        assert request.url.path == "/user/repos"
        payload = json.loads(request.content)
        assert payload["private"] is True
        return httpx.Response(201, json={
            "id": 456, "full_name": "account/tool", "private": True,
            "default_branch": "main",
        })

    github = adapter(handler, allow_mutations=True, allow_high_risk=True)
    try:
        result = github.create_repository("tool", confirm=True)
    finally:
        github.close()
    assert result["status"] == "succeeded"
    assert result["metadata"]["repository"] == "account/tool"


def test_personal_repository_creation_cannot_target_another_user():
    github = adapter(lambda request: httpx.Response(500), allow_mutations=True, allow_high_risk=True)
    try:
        with pytest.raises(ValueError, match="authenticated_user"):
            github.create_repository("tool", owner="someone-else", confirm=True)
    finally:
        github.close()


def test_repository_creation_requires_explicit_high_risk_adapter_capability():
    github = adapter(
        lambda request: httpx.Response(500),
        allow_mutations=True,
        allow_high_risk=False,
    )
    try:
        with pytest.raises(PermissionError, match="high-risk operations are disabled"):
            github.create_repository("tool", confirm=True)
    finally:
        github.close()
