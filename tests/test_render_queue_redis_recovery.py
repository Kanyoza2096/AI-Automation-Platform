"""RenderQueue must retain its Redis client so startup failures can recover."""
from __future__ import annotations

import sys
import types


class _FakeRedisConfig:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


class _FakeRedisClient:
    instances = []

    def __init__(self, config):
        self.config = config
        self.available = False
        self.writes = []
        self.instances.append(self)

    @property
    def is_available(self):
        return self.available

    def lpush(self, key, value):
        self.writes.append(("lpush", key, value))

    def set(self, key, value, ex=None):
        self.writes.append(("set", key, value, ex))


def test_render_queue_retains_unavailable_client_and_uses_it_after_recovery(monkeypatch):
    _FakeRedisClient.instances.clear()

    fake_settings_module = types.ModuleType("config.settings")
    fake_settings_module.settings = types.SimpleNamespace(
        redis_configured=True,
        upstash_redis_rest_url="https://test-kdo.upstash.io",
        upstash_redis_rest_token="test-token",
    )
    fake_redis_module = types.ModuleType("core.redis_client")
    fake_redis_module.RedisConfig = _FakeRedisConfig
    fake_redis_module.UpstashRedisClient = _FakeRedisClient

    monkeypatch.setitem(sys.modules, "config.settings", fake_settings_module)
    monkeypatch.setitem(sys.modules, "core.redis_client", fake_redis_module)

    from core.render_queue import RenderQueue, RenderTask

    queue = RenderQueue()
    client = _FakeRedisClient.instances[-1]

    assert queue._redis is client
    assert client.available is False

    # While Redis is unavailable, the existing in-memory fallback remains.
    first = RenderTask(
        brand_id="brand-test",
        caption="first",
        html="<p>first</p>",
        topic="first",
    )
    queue.enqueue_render(first)
    assert queue._fallback_queue == [first]
    assert client.writes == []

    # Once the retained client recovers, subsequent work uses durable Redis.
    client.available = True
    second = RenderTask(
        brand_id="brand-test",
        caption="second",
        html="<p>second</p>",
        topic="second",
    )
    queue.enqueue_render(second)

    assert queue._redis is client
    assert [write[0] for write in client.writes] == ["lpush", "set"]
    assert client.writes[0][1] == "kanyoza:render_queue"
    assert client.writes[1][1] == f"kanyoza:render_status:{second.task_id}"
