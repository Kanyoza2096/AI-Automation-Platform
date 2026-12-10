import asyncio
from types import SimpleNamespace

from services.pipeline.pipeline import AnalyticsStep
from workflows.post_workflow import RecordAnalyticsStep


class FakeAnalyticsRepository:
    def __init__(self):
        self.calls = []

    def record_post_published(self, topic, platform, post_id, *, workspace_id):
        self.calls.append({
            "topic": topic,
            "platform": platform,
            "post_id": post_id,
            "workspace_id": workspace_id,
        })


class FakeEventBus:
    def __init__(self):
        self.calls = []

    async def publish(self, event_name, payload, **kwargs):
        self.calls.append((event_name, payload, kwargs))


def test_post_workflow_analytics_step_uses_constructor_brand_workspace():
    repository = FakeAnalyticsRepository()
    brand = SimpleNamespace(id="brand-a", workspace_id="workspace-a")
    step = RecordAnalyticsStep(repository, brand)

    result = asyncio.run(step.async_run({
        "topic": "Tenant topic",
        "publish_results": {
            "facebook": {"ok": True, "post_id": "provider-post-a"},
        },
    }))

    assert result == {"recorded": 1}
    assert repository.calls == [{
        "topic": "Tenant topic",
        "platform": "facebook",
        "post_id": "provider-post-a",
        "workspace_id": "workspace-a",
    }]


def test_post_workflow_analytics_step_refuses_missing_workspace():
    repository = FakeAnalyticsRepository()
    step = RecordAnalyticsStep(repository, SimpleNamespace(id="brand-a", workspace_id=""))

    result = asyncio.run(step.async_run({
        "topic": "Unscoped topic",
        "publish_results": {
            "facebook": {"ok": True, "post_id": "provider-post-unscoped"},
        },
    }))

    assert result == {"recorded": 0}
    assert repository.calls == []


def test_content_generation_analytics_step_propagates_brand_scope_to_storage_and_bus():
    repository = FakeAnalyticsRepository()
    bus = FakeEventBus()
    brand = SimpleNamespace(id="brand-b", workspace_id="workspace-b")
    step = AnalyticsStep(repository, bus)

    result = asyncio.run(step.run_async({
        "brand": brand,
        "topic": "Scoped topic",
        "caption": "Scoped caption",
        "publish_results": {
            "facebook": {"status": "succeeded", "post_id": "provider-post-b"},
        },
    }))

    assert result == {"published": 1, "failed": 0}
    assert repository.calls == [{
        "topic": "Scoped topic",
        "platform": "facebook",
        "post_id": "provider-post-b",
        "workspace_id": "workspace-b",
    }]
    assert bus.calls[0][0] == "post_published"
    assert bus.calls[0][2]["workspace_id"] == "workspace-b"
    assert bus.calls[0][2]["brand_id"] == "brand-b"
