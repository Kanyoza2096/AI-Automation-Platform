import json
from types import SimpleNamespace

import pytest

from api.routers import workflows as workflow_routes


class FakeContainer:
    def __init__(self, brand, profile, factory):
        self.brand = brand
        self.profile = profile
        self.factory = factory

    def resolve(self, kind):
        name = getattr(kind, "__name__", "")
        if name == "BrandRepository":
            return SimpleNamespace(find_by_id=lambda _brand_id: self.brand)
        if name == "AIProfileRepository":
            return SimpleNamespace(find_by_id=lambda _profile_id: self.profile)
        raise AssertionError(f"Unexpected dependency: {name}")

    def try_resolve(self, kind):
        if kind == "PostPreviewWorkflowFactory":
            return self.factory
        return None


@pytest.mark.asyncio
async def test_post_preview_endpoint_is_workspace_scoped_and_non_publishing(monkeypatch):
    brand = SimpleNamespace(
        id="brand-preview",
        workspace_id="workspace-1",
        ai_profile_id="profile-1",
        name="Preview Brand",
        platform="facebook",
    )
    profile = SimpleNamespace(id="profile-1", workspace_id="workspace-1")
    calls = {}

    async def async_wrap(func, *args, **kwargs):
        return func(*args, **kwargs)

    async def workspace(_request):
        return "workspace-1"

    class FakeWorkflow:
        async def execute_async(self, initial_context):
            calls["context"] = initial_context
            return SimpleNamespace(
                success=True,
                workflow_name="post_preview",
                total_ms=12.5,
                last_output={
                    "mode": "preview_only",
                    "publishable": False,
                    "publish_attempted": False,
                    "caption": "Reviewed caption.",
                },
                failed_step=None,
                steps=[],
            )

    def factory(*args):
        calls["factory_args"] = args
        return FakeWorkflow()

    monkeypatch.setattr(workflow_routes, "_async_wrap", async_wrap)
    monkeypatch.setattr(workflow_routes, "require_workspace", workspace)

    response = await workflow_routes.preview_post(
        request=SimpleNamespace(),
        body={
            "brand_id": "brand-preview",
            "topic": "Kruskal's algorithm",
            "category": "Algorithms",
        },
        container=FakeContainer(brand, profile, factory),
        _auth=True,
    )
    payload = json.loads(response.body)

    assert response.status_code == 200
    assert payload["status"] == "preview_ready"
    assert payload["preview"]["publishable"] is False
    assert payload["publish_attempted"] is False
    assert calls["factory_args"] == (brand, profile, "Algorithms")
    assert calls["context"]["workspace_id"] == "workspace-1"
    assert calls["context"]["topic"] == "Kruskal's algorithm"
    assert calls["context"]["source"] == "manual_preview"


@pytest.mark.asyncio
async def test_post_preview_endpoint_rejects_cross_workspace_brand(monkeypatch):
    brand = SimpleNamespace(
        id="brand-other",
        workspace_id="workspace-2",
        ai_profile_id="profile-2",
        name="Other brand",
    )
    profile = SimpleNamespace(id="profile-2", workspace_id="workspace-2")

    async def async_wrap(func, *args, **kwargs):
        return func(*args, **kwargs)

    async def workspace(_request):
        return "workspace-1"

    monkeypatch.setattr(workflow_routes, "_async_wrap", async_wrap)
    monkeypatch.setattr(workflow_routes, "require_workspace", workspace)

    response = await workflow_routes.preview_post(
        request=SimpleNamespace(),
        body={"brand_id": "brand-other"},
        container=FakeContainer(brand, profile, lambda *args: None),
        _auth=True,
    )
    payload = json.loads(response.body)
    assert response.status_code == 404
    assert payload["ok"] is False


@pytest.mark.asyncio
async def test_post_preview_endpoint_requires_brand_id():
    response = await workflow_routes.preview_post(
        request=SimpleNamespace(),
        body={},
        container=FakeContainer(None, None, None),
        _auth=True,
    )
    payload = json.loads(response.body)
    assert response.status_code == 400
    assert payload["ok"] is False


@pytest.mark.asyncio
async def test_post_preview_endpoint_rejects_profile_from_other_workspace(monkeypatch):
    brand = SimpleNamespace(
        id="brand-preview",
        workspace_id="workspace-1",
        ai_profile_id="profile-1",
        name="Preview Brand",
    )
    profile = SimpleNamespace(id="profile-1", workspace_id="workspace-2")

    async def async_wrap(func, *args, **kwargs):
        return func(*args, **kwargs)

    async def workspace(_request):
        return "workspace-1"

    monkeypatch.setattr(workflow_routes, "_async_wrap", async_wrap)
    monkeypatch.setattr(workflow_routes, "require_workspace", workspace)

    response = await workflow_routes.preview_post(
        request=SimpleNamespace(),
        body={"brand_id": "brand-preview"},
        container=FakeContainer(brand, profile, lambda *args: None),
        _auth=True,
    )
    payload = json.loads(response.body)
    assert response.status_code == 404
    assert payload["ok"] is False
