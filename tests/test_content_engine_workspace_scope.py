"""Workspace identity contracts for ContentEngine AI Gateway calls."""

import asyncio
from types import SimpleNamespace

from services.content_engine import ContentEngine


def test_brand_workspace_identity_is_not_derived_from_brand_id():
    brand = SimpleNamespace(id="brand-123", slug="brand-slug", workspace_id="ws-456")

    assert ContentEngine._brand_id(brand) == "brand-123"
    assert ContentEngine._brand_workspace_id(brand) == "ws-456"


def test_brand_workspace_identity_supports_mapping_payloads():
    brand = {"id": "brand-123", "workspace_id": "ws-456"}

    assert ContentEngine._brand_id(brand) == "brand-123"
    assert ContentEngine._brand_workspace_id(brand) == "ws-456"


def test_missing_workspace_identity_fails_closed_for_supplied_brand():
    brand = SimpleNamespace(id="brand-123")

    try:
        ContentEngine._brand_workspace_id(brand)
    except ValueError as exc:
        assert str(exc) == "brand_workspace_id_required"
    else:
        raise AssertionError("A supplied brand without workspace ownership must fail closed")


def test_unbranded_legacy_diagnostic_call_remains_platform_scoped():
    assert ContentEngine._brand_workspace_id(None) == "platform"


def test_all_content_generation_gateway_paths_receive_brand_workspace_id():
    engine = ContentEngine()
    brand = SimpleNamespace(
        id="brand-123",
        workspace_id="ws-456",
        name="Test brand",
        style_category=None,
    )
    gateway_scopes = []

    engine._select_topic = lambda **_: ("Test topic", "general")

    async def no_op_event(*_args, **_kwargs):
        return None

    async def no_last_axis(_brand_id):
        return None

    engine._emit_dashboard_event = no_op_event
    engine._get_last_used_axis = no_last_axis
    engine._prefers_free_form = lambda *_args: True
    engine._build_prompt = lambda **_kwargs: "test prompt"
    engine._axis_from_builder = lambda: None

    def generate_text(_prompt, **kwargs):
        gateway_scopes.append(kwargs["workspace_id"])
        return None, "unavailable"

    async def generate_structured(*, topic, prompt, workspace_id):
        gateway_scopes.append(workspace_id)
        return None

    engine._llm_generate_text = generate_text
    engine._generate_structured_content = generate_structured
    engine._failed_generation_result = lambda **kwargs: {
        "publishable": False,
        "error": kwargs["reason"],
    }

    result = asyncio.run(engine.generate_post(brand=brand, topic="Test topic"))

    assert result["publishable"] is False
    assert gateway_scopes == ["ws-456", "ws-456", "ws-456"]


def test_content_generation_does_not_call_gateway_for_unscoped_brand():
    engine = ContentEngine()
    brand = SimpleNamespace(id="brand-123", workspace_id=None)
    gateway_called = False

    def generate_text(*_args, **_kwargs):
        nonlocal gateway_called
        gateway_called = True
        return "unexpected", "full"

    engine._llm_generate_text = generate_text
    engine._failed_generation_result = lambda **kwargs: {
        "publishable": False,
        "error": kwargs["reason"],
    }

    result = asyncio.run(engine.generate_post(brand=brand, topic="Test topic"))

    assert result["publishable"] is False
    assert result["error"] == "brand_workspace_id_required"
    assert gateway_called is False
