"""The local publish sink is non-delivering and integrates with the real
canonical connector boundary without producing publish authority.

These tests call the real ``_connector_execute`` (execution-managed path), which
is the exact provider boundary the governed pipeline uses. The sink replaces
only the provider transport; no network client is ever constructed.
"""
from __future__ import annotations

import asyncio

from domain.publishing.canonical_pipeline import (
    CONNECTOR_STATUS_SUCCEEDED,
    CONNECTOR_STATUS_UNCERTAIN,
    _connector_execute,
)
from services.local_publish_sink import (
    SINK_PREFIX,
    LocalPublishSink,
    build_local_sink_container,
)


def _execute(container):
    return asyncio.run(
        _connector_execute(
            container=container,
            workspace_id="ws-sink",
            brand_id=None,
            platform="facebook",
            caption="local caption",
            topic="local topic",
            decision_id="decision-sink",
            idempotency_key="sink:1",
            allow_simulate=False,
            execution_managed=True,
        )
    )


def test_sink_publish_returns_synthetic_receipt_without_network():
    sink = LocalPublishSink()
    first = sink.publish("hello", idempotency_key="k1")
    second = sink.publish("hello", idempotency_key="k2")
    assert first["ok"] is True
    assert first["post_id"].startswith(SINK_PREFIX)
    assert first["post_id"] != second["post_id"]
    assert first["mode"] == "local_sink"
    assert first["simulated"] is True
    assert first["is_real_publication"] is False
    assert sink.network_calls == 0
    assert len(sink.calls) == 2
    assert sink.health()["mode"] == "local_sink"


def test_sink_is_idempotent_per_key():
    sink = LocalPublishSink()
    first = sink.publish("hello", idempotency_key="same-key")
    replay = sink.publish("hello", idempotency_key="same-key")
    assert first["post_id"] == replay["post_id"]
    assert sink.network_calls == 0


def test_container_exposes_only_the_sink():
    container = build_local_sink_container()
    assert set(container.social_plugins) == {"facebook"}
    assert container.supabase_service is None
    assert container.try_resolve(object) is None


def test_connector_boundary_classifies_sink_as_succeeded_and_simulated():
    container = build_local_sink_container()
    result = _execute(container)
    assert result["status"] == CONNECTOR_STATUS_SUCCEEDED
    assert result["platform_post_id"].startswith(SINK_PREFIX)
    # Never claim a live production publication for a local sink receipt.
    assert result["mode"] == "local_sink"
    assert result["simulated"] is True
    assert container.local_sink.network_calls == 0


def test_real_provider_result_without_mode_stays_live():
    """A normal connector result (no declared mode) is still classified live."""

    class _RealLike:
        def publish(self, content, image_url=None, **kwargs):
            return {"ok": True, "post_id": "111_222", "outcome": "succeeded"}

    class _Container:
        social_plugins = {"facebook": _RealLike()}
        industry_plugins = {}
        supabase_service = None

        def try_resolve(self, _iface):
            return None

    result = _execute(_Container())
    assert result["status"] == CONNECTOR_STATUS_SUCCEEDED
    assert result["platform_post_id"] == "111_222"
    assert result["mode"] == "live"
    assert result["simulated"] is False


def test_missing_connector_simulation_is_never_success():
    """With no plugin and allow_simulate=True the pipeline stays uncertain."""

    class _Empty:
        social_plugins = {}
        industry_plugins = {}
        supabase_service = None

        def try_resolve(self, _iface):
            return None

    result = asyncio.run(
        _connector_execute(
            container=_Empty(),
            workspace_id="ws-sink",
            brand_id=None,
            platform="facebook",
            caption="x",
            topic="y",
            decision_id="decision-empty",
            idempotency_key="sink:empty",
            allow_simulate=True,
            execution_managed=True,
        )
    )
    assert result["status"] == CONNECTOR_STATUS_UNCERTAIN
    assert result["platform_post_id"] is None
