from types import SimpleNamespace

from services.scheduled_post_scope import brand_belongs_to_workspace


def test_brand_scope_accepts_same_workspace():
    brand = SimpleNamespace(id="brand-1", workspace_id="ws-1")
    assert brand_belongs_to_workspace(brand, "ws-1") is True


def test_brand_scope_rejects_cross_workspace():
    brand = SimpleNamespace(id="brand-1", workspace_id="ws-2")
    assert brand_belongs_to_workspace(brand, "ws-1") is False


def test_brand_scope_rejects_missing_brand_or_workspace():
    assert brand_belongs_to_workspace(None, "ws-1") is False
    assert brand_belongs_to_workspace(SimpleNamespace(id="brand-1", workspace_id=""), "ws-1") is False
    assert brand_belongs_to_workspace(SimpleNamespace(id="brand-1", workspace_id="ws-1"), "") is False


def test_create_post_route_uses_the_workspace_scope_guard():
    from pathlib import Path

    source = Path("api/routers/posts.py").read_text(encoding="utf-8")
    assert "brand_belongs_to_workspace" in source
    assert "brand_id does not belong to the authenticated workspace" in source
